#!/usr/bin/env python3
"""One-way GitHub -> CNB backup of public repositories (Python 3 stdlib + git only).

Usage:
  CNB_SYNC_TOKEN=... python scripts/sync_cnb_backup.py                 # every repository
  CNB_SYNC_TOKEN=... python scripts/sync_cnb_backup.py --repo gpool    # a single one

What it does for each repository in REPOS:
  1. Compares branches and tags on both sides and, when they differ, pushes exactly
     refs/heads/* and refs/tags/* (never refs/pull/*, never `--mirror`, never a deletion).
  2. Copies published GitHub releases that CNB does not have yet, checking the SHA-256 of
     every attachment. Attachments up to 32 MB stay in memory. If CNB refuses an `.exe`,
     the unchanged file is uploaded inside `<name>.exe.zip` and the release notes list both
     checksums.

Safety rules enforced in code:
  * Every CNB URL must be inside the `qua_drant` organization and name a listed repository.
  * HTTP DELETE is always refused and redirects are never followed with credentials.
  * The token is read from the environment, reaches git only through GIT_CONFIG_* variables,
    and never appears in a command line, a file, or the output.

The target repositories must already exist on CNB.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import (
    Any, BinaryIO, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union,
)


GITHUB_OWNER = "Qua-Drant"
TARGET_ORG = "qua_drant"

# Repository name -> default branch.
REPOS: Mapping[str, str] = {
    "Tideline": "main",
    "VoxAero": "main",
    "strandline": "main",
    "gpool": "main",
    "2025_LiDAR_PCTools": "main",
    "Geodesy-Experiment": "main",
    "Tuneprint": "main",
    "P2Txt": "master",
    "Qua-Drant": "main",
    "One-Decision": "main",
    "GAMOF": "main",
}

CNB_API = "https://api.cnb.cool"
CNB_WEB = "https://cnb.cool"
GITHUB_API = "https://api.github.com"
GITHUB_WEB = "https://github.com"

HEADS_REFSPEC = "+refs/heads/*:refs/heads/*"
TAGS_REFSPEC = "+refs/tags/*:refs/tags/*"

ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH"})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})
# Client errors that can mean "this file type is not accepted" (401/404/409/429 cannot).
EXE_REFUSED_STATUSES = frozenset({400, 403, 406, 415, 422})

HTTP_TIMEOUT = 60
TRANSFER_TIMEOUT = 600
GIT_TIMEOUT = 1500
ATTEMPTS = 3
CHUNK = 1024 * 1024
MEMORY_LIMIT = 32 * 1024 * 1024
ZIP_DATE = (1980, 1, 1, 0, 0, 0)

NOTE_START = "<!-- cnb-backup:exe-zip:start -->"
NOTE_END = "<!-- cnb-backup:exe-zip:end -->"


# --------------------------------------------------------------------------- errors


class BackupError(Exception):
    """Base class; messages are safe to print once passed through Redactor.scrub."""


class GuardError(BackupError):
    """A request was refused locally before anything was sent."""


class TransportError(BackupError):
    """No usable HTTP response: timeout, connection failure, TLS failure."""


class ResponseError(BackupError):
    """A 2xx response whose body is empty, malformed or incomplete."""


class HttpStatusError(BackupError):
    def __init__(self, method: str, url: str, status: int, detail: str = "") -> None:
        self.status = status
        super().__init__(f"HTTP {status} for {method} {display_url(url)}" + (f": {detail}" if detail else ""))


class PermissionMissing(BackupError):
    """The token is valid for code but has no release permission (HTTP 403)."""

    status = 403


# --------------------------------------------------------------------------- secrets


def basic_credential(token: str) -> str:
    return base64.b64encode(f"cnb:{token}".encode("utf-8")).decode("ascii")


class Redactor:
    """Replaces every known form of a secret with ***."""

    def __init__(self) -> None:
        self._forms: List[str] = []

    def add(self, token: str) -> None:
        forms = {token, urllib.parse.quote(token, safe="")}
        for raw in (token, f"cnb:{token}"):
            encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            forms |= {encoded, encoded.rstrip("="), urllib.parse.quote(encoded, safe="")}
        self._forms = sorted(forms | set(self._forms), key=len, reverse=True)

    def scrub(self, text: Any) -> str:
        result = str(text)
        for form in self._forms:
            result = result.replace(form, "***")
        return re.sub(r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/=._~-]{16,}", r"\1 ***", result)

    def leaks(self, text: str) -> bool:
        return any(form in text for form in self._forms)


def validate_token(raw: str) -> str:
    token = raw.strip()
    if not token:
        raise BackupError("the CNB token is empty")
    if not re.fullmatch(r"[\x21-\x7e]{8,512}", token):
        raise BackupError("the CNB token has an unexpected format (spaces, line breaks or length)")
    return token


def display_url(url: str) -> str:
    """URL without query string or one-time upload token, for messages."""
    parts = urllib.parse.urlsplit(url)
    path = re.sub(r"(/asset-upload-confirmation/).*", r"\1***", parts.path)
    return f"{parts.scheme}://{parts.netloc}{path}"


# --------------------------------------------------------------------------- guard


def fully_unquote(url: str) -> str:
    for _ in range(6):
        following = urllib.parse.unquote(url)
        if following == url:
            return url
        url = following
    raise GuardError("URL is percent-encoded too many times")


def checked_forms(url: str) -> Tuple[str, str]:
    """The URL as given and fully decoded; refuses control characters and relative segments."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise GuardError("URL contains whitespace, control characters or a backslash")
    decoded = fully_unquote(url)
    if re.search(r"[\x00-\x1f\x7f\\]", decoded):
        raise GuardError("URL contains encoded control characters or a backslash")
    # Split at ? and # as well: neither "/..%3f" nor "%3f/.." may hide a relative segment.
    if {".", ".."} & set(re.split(r"[/?#]", f"{url}/{decoded}")):
        raise GuardError("URL contains a relative path segment")
    return url, decoded


class Guard:
    """Decides which CNB URLs may ever be contacted. There is no switch to turn it off."""

    pattern = re.compile(r"https://(api\.)?cnb\.cool/qua_drant/")
    forbidden_words: Tuple[str, ...] = ()
    organization_paths: Tuple[str, ...] = ()

    def check(self, method: str, url: str) -> None:
        if method not in ALLOWED_METHODS:
            raise GuardError(f"HTTP method {method!r} is not allowed")
        for form in checked_forms(url):
            self._check_form(form)

    def _check_form(self, url: str) -> None:
        shown = display_url(url)
        if any(word in url.lower() for word in self.forbidden_words):
            raise GuardError("URL contains a forbidden word")
        if not self.pattern.match(url):
            raise GuardError(f"URL is outside the allowed CNB area: {shown}")
        segments = urllib.parse.urlsplit(url).path.split("/")[1:]
        if segments[0] != TARGET_ORG:
            return
        scope = segments[1] if len(segments) > 1 else ""
        if scope in ("", "-"):
            if "/" + "/".join(segments) not in self.organization_paths:
                raise GuardError(f"organization-level URL is not allowed: {shown}")
        elif scope.removesuffix(".git") not in REPOS:
            raise GuardError(f"repository is not on the list: {shown}")


# --------------------------------------------------------------------------- HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _GitHubDownloadRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        parts = urllib.parse.urlsplit(newurl)
        host = parts.hostname or ""
        if parts.scheme != "https" or not (host == "github.com" or host.endswith(".githubusercontent.com")):
            raise GuardError(f"unexpected download redirect to {parts.scheme}://{host}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextlib.contextmanager
def open_url(opener: Any, request: urllib.request.Request, timeout: int) -> Iterator[Any]:
    """Opens a request and maps every failure to TransportError or HttpStatusError."""
    try:
        with opener.open(request, timeout=timeout) as response:
            yield response
    except urllib.error.HTTPError as error:
        detail = ""
        with contextlib.suppress(Exception):
            detail = " ".join(error.read(2048).decode("utf-8", "replace").split())[:300]
        error.close()
        raise HttpStatusError(request.get_method(), request.full_url, error.code, detail) from None
    except (OSError, http.client.HTTPException) as error:
        if is_blocked_file(error):
            raise
        reason = getattr(error, "reason", None) or error
        raise TransportError(
            f"{request.get_method()} {display_url(request.full_url)} failed: {type(error).__name__}: {reason}"
        ) from None


def is_blocked_file(error: BaseException) -> bool:
    """A local file was removed or locked by other software (225: Windows virus protection).

    urllib wraps connection problems in URLError, so these types only come from files.
    """
    return isinstance(error, (FileNotFoundError, PermissionError)) or getattr(error, "winerror", None) == 225


def parse_json(raw: bytes, what: str) -> Any:
    if not raw.strip():
        raise ResponseError(f"empty response for {what}")
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ResponseError(f"response for {what} is not valid JSON") from None


def retry(action: Callable[[], Any]) -> Any:
    """Repeats an idempotent action after a transport failure, HTTP 429 or HTTP 5xx."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except (TransportError, HttpStatusError) as error:
            temporary = not isinstance(error, HttpStatusError) or error.status == 429 or error.status >= 500
            if not temporary or attempt == ATTEMPTS:
                raise
            time.sleep(2 ** attempt)


class Attachment(NamedTuple):
    """A release file, either in memory or on disk."""

    name: str
    data: Union[bytes, Path]

    def open(self) -> BinaryIO:
        return io.BytesIO(self.data) if isinstance(self.data, bytes) else self.data.open("rb")

    @property
    def size(self) -> int:
        return len(self.data) if isinstance(self.data, bytes) else self.data.stat().st_size

    @property
    def sha256(self) -> str:
        with self.open() as stream:
            return sha256_stream(stream)


class CnbClient:
    """The only way this script talks to the CNB API."""

    def __init__(
        self,
        token: Optional[str],
        *,
        guard: Optional[Guard] = None,
        allow_write: bool = True,
        opener: Any = None,
    ) -> None:
        self.guard = guard or Guard()
        self.writes = 0
        self._token = token
        self._allow_write = allow_write
        self._opener = opener or urllib.request.build_opener(_NoRedirect)
        self._upload_urls: Set[str] = set()

    def request(self, method: str, path_or_url: str, body: Any = None) -> Any:
        """Sends one JSON request and returns the decoded body (None when it is empty)."""
        url = path_or_url if path_or_url.startswith("https://") else CNB_API + path_or_url
        self.guard.check(method, url)
        if method in WRITE_METHODS and not self._allow_write:
            raise GuardError(f"read-only mode refused {method} {display_url(url)}")
        headers = {"Accept": "application/vnd.cnb.api+json", "User-Agent": "cnb-backup"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method in WRITE_METHODS:
            data = b""

        def send() -> Any:
            if method in WRITE_METHODS:
                self.writes += 1
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            with open_url(self._opener, request, HTTP_TIMEOUT) as response:
                raw = response.read()
            return parse_json(raw, f"{method} {display_url(url)}") if raw.strip() else None

        return send() if method in WRITE_METHODS else retry(send)

    def get_or_none(self, path: str) -> Any:
        try:
            return self.request("GET", path)
        except HttpStatusError as error:
            if error.status == 404:
                return None
            raise

    def upload_asset(self, repo: str, release_id: str, source: Attachment, *, overwrite: bool) -> None:
        """Uploads one attachment: ask for a one-time URL, PUT the file, confirm."""
        releases = f"/{TARGET_ORG}/{repo}/-/releases/"
        address = f"{releases}{urllib.parse.quote(str(release_id), safe='')}/asset-upload-url"

        def send() -> None:
            form = {"asset_name": source.name, "size": source.size, "ttl": 0, "overwrite": overwrite}
            ticket = self.request("POST", address, form)
            upload_url = (ticket or {}).get("upload_url")
            verify_url = (ticket or {}).get("verify_url")
            if not upload_url or not verify_url:
                raise ResponseError(f"CNB returned no upload address for {source.name}")
            self.guard.check("POST", verify_url)
            confirm_path = urllib.parse.urlsplit(verify_url).path
            if not confirm_path.startswith(releases) or "/asset-upload-confirmation/" not in confirm_path:
                raise GuardError(f"unexpected upload confirmation address: {display_url(verify_url)}")
            self._upload_urls.add(upload_url)
            self._put_file(upload_url, source)
            self.request("POST", verify_url)

        retry(send)

    def _put_file(self, url: str, source: Attachment) -> None:
        """PUT to a pre-signed address that CNB has just issued; sent without the token."""
        if url not in self._upload_urls:
            raise GuardError("upload address was not issued by CNB")
        self._upload_urls.discard(url)
        plain = fully_unquote(url).lower()
        if urllib.parse.urlsplit(url).scheme != "https" or any(word in plain for word in self.guard.forbidden_words):
            raise GuardError("upload address is not acceptable")
        if not self._allow_write:
            raise GuardError("read-only mode refused an upload")
        self.writes += 1
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(source.size),
            "User-Agent": "cnb-backup",
        }
        with source.open() as stream:
            request = urllib.request.Request(url, data=stream, headers=headers, method="PUT")
            with open_url(self._opener, request, TRANSFER_TIMEOUT) as response:
                response.read()


class GitHubReader:
    """Read-only access to public GitHub data; never sees the CNB token."""

    def __init__(self, token: Optional[str] = None, *, opener: Any = None, download_opener: Any = None) -> None:
        self._token = token
        self._opener = opener or urllib.request.build_opener(_NoRedirect)
        self._download_opener = download_opener or urllib.request.build_opener(_GitHubDownloadRedirect)

    def api(self, path: str) -> Any:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "cnb-backup"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        def fetch() -> Any:
            with open_url(
                self._opener, urllib.request.Request(f"{GITHUB_API}/{path}", headers=headers), HTTP_TIMEOUT
            ) as response:
                return parse_json(response.read(), f"GitHub {path}")

        return retry(fetch)

    def releases(self, repo: str) -> List[Dict[str, Any]]:
        """Published releases, oldest first; drafts are left out."""
        found: List[Dict[str, Any]] = []
        for page in range(1, 100):
            batch = self.api(f"repos/{GITHUB_OWNER}/{repo}/releases?per_page=100&page={page}")
            if not isinstance(batch, list):
                raise ResponseError(f"GitHub release list of {repo} is not a list")
            found += batch
            if len(batch) < 100:
                break
        published = [release for release in found if not release.get("draft")]
        return sorted(published, key=lambda release: release.get("published_at") or "")

    def latest_tag(self, repo: str) -> Optional[str]:
        try:
            return self.api(f"repos/{GITHUB_OWNER}/{repo}/releases/latest").get("tag_name")
        except HttpStatusError as error:
            if error.status == 404:
                return None
            raise

    def download(self, repo: str, asset: Mapping[str, Any], folder: Optional[Path]) -> Attachment:
        """Downloads one attachment to `folder`, or to memory without one, and checks size and SHA-256."""
        name = safe_asset_name(asset["name"])
        url = asset["browser_download_url"]
        if not url.startswith(f"{GITHUB_WEB}/{GITHUB_OWNER}/{repo}/releases/download/"):
            raise GuardError(f"unexpected download address for {name}")

        def fetch() -> Attachment:
            request = urllib.request.Request(url, headers={"User-Agent": "cnb-backup"})
            with open_url(self._download_opener, request, TRANSFER_TIMEOUT) as response:
                if folder is None:
                    return Attachment(name, response.read(asset["size"] + 1))
                with (folder / name).open("wb") as out:
                    shutil.copyfileobj(response, out, CHUNK)
                return Attachment(name, folder / name)

        attachment = retry(fetch)
        if attachment.size != asset["size"]:
            raise BackupError(f"{name}: downloaded size differs from GitHub")
        expected = github_sha256(asset)
        if expected and attachment.sha256 != expected:
            raise BackupError(f"{name}: downloaded SHA-256 differs from GitHub")
        return attachment


# --------------------------------------------------------------------------- files


def safe_asset_name(name: str) -> str:
    if not name or name in (".", "..") or re.search(r'[\x00-\x1f/\\:*?"<>|]', name):
        raise GuardError(f"attachment name is not acceptable: {name!r}")
    return name


def sha256_stream(stream: Any) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def github_sha256(asset: Mapping[str, Any]) -> Optional[str]:
    algorithm, _, value = (asset.get("digest") or "").partition(":")
    return value.lower() if algorithm == "sha256" and value else None


def wrap_exe(source: Attachment) -> Attachment:
    """Stores `source` unchanged in `<name>.zip`; the same input always gives the same bytes."""
    name = source.name + ".zip"
    in_memory = isinstance(source.data, bytes)
    target: Any = io.BytesIO() if in_memory else source.data.with_name(name)
    info = zipfile.ZipInfo(source.name, ZIP_DATE)
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    info.file_size = source.size
    with zipfile.ZipFile(target, "w") as archive, source.open() as stream:
        with archive.open(info, "w") as entry:
            shutil.copyfileobj(stream, entry, CHUNK)
    packed = Attachment(name, target.getvalue() if in_memory else target)
    if sha256_zip_entry(packed, source.name) != source.sha256:
        raise BackupError(f"{name}: content differs from the original after packing")
    return packed


def sha256_zip_entry(packed: Attachment, name: str) -> str:
    with packed.open() as stream, zipfile.ZipFile(stream) as archive:
        if archive.namelist() != [name]:
            raise BackupError(f"{packed.name}: unexpected archive content")
        with archive.open(name) as entry:
            return sha256_stream(entry)


@contextlib.contextmanager
def temporary_folder() -> Iterator[Path]:
    """Temporary folder that is always removed, including git's read-only object files."""
    folder = tempfile.mkdtemp(prefix="cnb-backup-")

    def make_writable(function: Callable[[str], Any], path: str, _: Any) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.chmod(path, stat.S_IWRITE)
            function(path)

    try:
        yield Path(folder)
    finally:
        handler = {"onexc" if sys.version_info >= (3, 12) else "onerror": make_writable}
        shutil.rmtree(folder, **handler)


# --------------------------------------------------------------------------- git


class Git:
    """Runs git with a clean environment; the CNB token travels only in GIT_CONFIG_*."""

    OPTIONS = (
        "-c", "credential.helper=",
        "-c", "http.followRedirects=false",
        "-c", "http.sslVerify=true",
        "-c", "protocol.version=2",
    )
    DROPPED = re.compile(
        r"GIT_(CONFIG_(COUNT|KEY_\d+|VALUE_\d+|PARAMETERS)|TRACE.*|CURL_VERBOSE|SSL_NO_VERIFY"
        r"|DIR|WORK_TREE|INDEX_FILE|OBJECT_DIRECTORY|ASKPASS)|SSH_ASKPASS|CNB_.*|GITHUB_TOKEN|GH_TOKEN",
        re.IGNORECASE,
    )

    def __init__(self, token: Optional[str], *, guard: Optional[Guard] = None, redactor: Optional[Redactor] = None):
        self._token = token
        self._guard = guard or Guard()
        self._redactor = redactor or Redactor()
        if token:
            self._redactor.add(token)
        self._rewrites: Optional[List[str]] = None

    def _environment(self, with_token: bool) -> Dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not self.DROPPED.fullmatch(key)}
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", LC_ALL="C")
        if with_token and self._token:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = f"http.{CNB_WEB}/.extraheader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic_credential(self._token)}"
        return env

    def _run(self, arguments: Sequence[str], *, with_token: bool = False, ok: Iterable[int] = (0,)) -> str:
        command = ["git", *self.OPTIONS, *arguments]
        if self._redactor.leaks("\0".join(command)):
            raise GuardError("refusing to put a secret on the git command line")
        try:
            result = subprocess.run(
                command, env=self._environment(with_token), stdin=subprocess.DEVNULL,
                capture_output=True, timeout=GIT_TIMEOUT, check=False,
            )
        except subprocess.TimeoutExpired:
            raise TransportError(f"git {arguments[0]} timed out after {GIT_TIMEOUT} s") from None
        if result.returncode not in ok:
            detail = self._redactor.scrub(result.stderr.decode("utf-8", "replace")).strip()[-600:]
            raise BackupError(f"git {arguments[0]} failed with exit code {result.returncode}: {detail}")
        return result.stdout.decode("utf-8", "replace")

    def source_url(self, repo: str) -> str:
        if repo not in REPOS:
            raise GuardError(f"repository is not on the list: {repo}")
        return f"{GITHUB_WEB}/{GITHUB_OWNER}/{repo}.git"

    def target_url(self, repo: str) -> str:
        url = f"{CNB_WEB}/{TARGET_ORG}/{repo}.git"
        self._guard.check("POST", url)
        if self._rewrites is None:
            output = self._run(["config", "--get-regexp", r"^url\..*\.(push)?insteadof$"], ok=(0, 1))
            self._rewrites = [line.partition(" ")[2] for line in output.splitlines()]
        if any(prefix and url.startswith(prefix) for prefix in self._rewrites):
            raise GuardError("a local git url.*.insteadOf setting would redirect CNB traffic")
        return url

    def clone(self, repo: str, folder: Path) -> Path:
        bare = folder / f"{repo}.git"
        self._run(["clone", "--quiet", "--bare", "--template=", self.source_url(repo), str(bare)])
        return bare

    def local_refs(self, bare: Path) -> Dict[str, str]:
        output = self._run([
            "--git-dir", str(bare), "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/tags",
        ])
        return parse_refs(output)

    def source_refs(self, repo: str) -> Dict[str, str]:
        return parse_refs(retry(lambda: self._run(["ls-remote", self.source_url(repo)])))

    def target_refs(self, repo: str) -> Dict[str, str]:
        url = self.target_url(repo)
        return parse_refs(retry(lambda: self._run(["ls-remote", url], with_token=True)))

    def push(self, bare: Path, repo: str, refspecs: Sequence[str]) -> None:
        default = f"refs/heads/{REPOS[repo]}"
        if not set(refspecs) <= {HEADS_REFSPEC, TAGS_REFSPEC, f"+{default}:{default}"}:
            raise GuardError("refspec is not on the list")
        self._run(
            ["--git-dir", str(bare), "push", "--quiet", "--no-verify", self.target_url(repo), *refspecs],
            with_token=True,
        )


def parse_refs(text: str) -> Dict[str, str]:
    """`<sha> <ref>` lines as {ref: sha}, without peeled tags."""
    refs: Dict[str, str] = {}
    for line in text.splitlines():
        sha, _, name = line.strip().replace("\t", " ").partition(" ")
        if name and not name.endswith("^{}"):
            refs[name] = sha
    return refs


def branches_and_tags(refs: Mapping[str, str]) -> Dict[str, str]:
    return {name: sha for name, sha in refs.items() if name.startswith(("refs/heads/", "refs/tags/"))}


def differing_refs(source: Mapping[str, str], target: Mapping[str, str]) -> List[str]:
    return sorted(name for name, sha in source.items() if target.get(name) != sha)


def sync_git(git: Git, repo: str) -> Dict[str, Any]:
    """Makes every source branch and tag identical on CNB. Extra refs on CNB are kept."""
    source = branches_and_tags(git.source_refs(repo))
    default = f"refs/heads/{REPOS[repo]}"
    if default not in source:
        raise BackupError(f"{repo}: default branch {REPOS[repo]} is missing on GitHub")
    target = git.target_refs(repo)
    pushed = bool(differing_refs(source, target))
    if pushed:
        with temporary_folder() as folder:
            bare = git.clone(repo, folder)
            source = git.local_refs(bare)
            if default not in target:
                # First push: a lone default branch lets the server choose it as HEAD.
                git.push(bare, repo, [f"+{default}:{default}"])
            git.push(bare, repo, [HEADS_REFSPEC, TAGS_REFSPEC])
        target = git.target_refs(repo)
        wrong = differing_refs(source, target)
        if wrong:
            raise BackupError(f"{repo}: {len(wrong)} ref(s) differ after the push, first: {wrong[0]}")
    return {
        "pushed": pushed,
        "heads": sum(name.startswith("refs/heads/") for name in source),
        "tags": sum(name.startswith("refs/tags/") for name in source),
        "refs": branches_and_tags(target),
        "only_on_cnb": sorted(set(branches_and_tags(target)) - set(source)),
        "pull_refs_on_cnb": sorted(name for name in target if name.startswith("refs/pull/")),
    }


# --------------------------------------------------------------------------- releases


def cnb_sha256(asset: Mapping[str, Any]) -> Optional[str]:
    if (asset.get("hash_algo") or "").lower().replace("-", "") != "sha256":
        return None
    return (asset.get("hash_value") or "").lower() or None


def same_text(left: Optional[str], right: Optional[str]) -> bool:
    def normalize(text: Optional[str]) -> str:
        return (text or "").replace("\r\n", "\n").strip()

    return normalize(left) == normalize(right)


def checksum_row(item: Mapping[str, str]) -> str:
    return f"| `{item['exe']}` | `{item['exe_sha256']}` | `{item['zip']}` | `{item['zip_sha256']}` |"


def release_body(original: Optional[str], wrapped: Sequence[Mapping[str, str]]) -> str:
    """GitHub release notes, preceded by a checksum table when an .exe had to be wrapped."""
    if not wrapped:
        return original or ""
    rows = "\n".join(checksum_row(item) for item in wrapped)
    return (
        f"{NOTE_START}\n"
        "> CNB 未接受 `.exe` 附件，下列文件原样装入 ZIP（未压缩、未修改）。`SHA256SUMS.txt` 对应解压后的 `.exe`。\n"
        "> CNB did not accept the `.exe` files, so each one is stored unchanged inside a ZIP. "
        "`SHA256SUMS.txt` applies to the extracted `.exe`.\n\n"
        "| 原文件 / File | SHA-256 (.exe) | 封装包 / Archive | SHA-256 (.zip) |\n"
        "|---|---|---|---|\n"
        f"{rows}\n{NOTE_END}\n\n{original or ''}"
    )


class ReleaseSync:
    """Copies GitHub releases of one repository to CNB; safe to run again at any time.

    Attachments up to `memory_limit` bytes are never written to disk.
    """

    def __init__(
        self, client: CnbClient, github: GitHubReader, repo: str, log: Callable[[str], None],
        *, memory_limit: int = MEMORY_LIMIT,
    ) -> None:
        self.client = client
        self.github = github
        self.repo = repo
        self.log = log
        self.memory_limit = memory_limit
        self.base = f"/{TARGET_ORG}/{repo}/-/releases"

    def run(self, target_refs: Mapping[str, str]) -> List[Dict[str, Any]]:
        releases = self.github.releases(self.repo)
        latest = self.github.latest_tag(self.repo) if releases else None
        return [self._sync(release, latest, target_refs) for release in releases]

    def _find(self, tag: str) -> Optional[Dict[str, Any]]:
        return self.client.get_or_none(f"{self.base}/tags/{urllib.parse.quote(tag, safe='')}")

    def _sync(self, release: Mapping[str, Any], latest: Optional[str], refs: Mapping[str, str]) -> Dict[str, Any]:
        tag = release["tag_name"]
        if f"refs/tags/{tag}" not in refs:
            raise BackupError(f"{self.repo} {tag}: the tag is not on CNB, so the release was not created")
        fields = {
            "name": release.get("name") or tag,
            "prerelease": bool(release.get("prerelease")),
            "make_latest": "true" if tag == latest else "false",
        }
        created = False
        try:
            current = self._find(tag)
            if current is None:
                body = {"tag_name": tag, "body": release.get("body") or "", "draft": False, **fields}
                self.client.request("POST", self.base, body)
                created = True
                current = self._find(tag)
        except HttpStatusError as error:
            if error.status == 403 and not created:
                raise PermissionMissing(f"{self.repo} {tag}: {error}") from None
            raise  # 401 means the token itself is invalid and must fail the run
        if not current or not current.get("id"):
            raise ResponseError(f"{self.repo} {tag}: CNB did not return the release")

        existing = {asset.get("name"): asset for asset in current.get("assets") or []}
        assets = [asset for asset in release.get("assets") or [] if asset.get("state", "uploaded") == "uploaded"]
        # Attachments that are already in place are skipped; None means "upload it".
        placed = {asset["name"]: self._placed(asset, existing, current.get("body") or "") for asset in assets}
        for asset in assets:
            if placed[asset["name"]] is None:
                try:
                    placed[asset["name"]] = self._copy(asset, str(current["id"]), existing)
                except OSError as error:
                    if not is_blocked_file(error):
                        raise
                    raise BackupError(
                        f"{self.repo} {tag}: the local copy of {asset['name']} was removed or locked, "
                        f"possibly by security software ({type(error).__name__})"
                    ) from None

        wrapped = [item for item in placed.values() if item and "zip" in item]
        final = self._find(tag) or {}
        body = release_body(release.get("body"), wrapped)
        if not same_text(final.get("body"), body) or not same_text(final.get("name"), fields["name"]):
            self.client.request("PATCH", f"{self.base}/{current['id']}", {"body": body, **fields})
            final = self._find(tag) or {}
        self._verify(tag, final, body, assets, placed)
        self.log(f"  release {tag}: {'created' if created else 'checked'}, {len(assets)} attachment(s)")
        return {
            "tag": tag,
            "created": created,
            "assets": len(assets),
            "wrapped": [item["zip"] for item in wrapped],
            "refusals": [item["refusal"] for item in wrapped if "refusal" in item],
        }

    @staticmethod
    def _placed(asset: Mapping[str, Any], existing: Mapping[str, Any], body: str) -> Optional[Dict[str, str]]:
        digest = github_sha256(asset)
        direct = existing.get(asset["name"])
        if direct and direct.get("size") == asset["size"] and digest and cnb_sha256(direct) == digest:
            return {"name": asset["name"], "sha256": digest}
        packed = existing.get(asset["name"] + ".zip")
        if asset["name"].lower().endswith(".exe") and packed and digest and cnb_sha256(packed):
            item = {
                "exe": asset["name"], "exe_sha256": digest,
                "zip": asset["name"] + ".zip", "zip_sha256": cnb_sha256(packed) or "",
            }
            # The size alone proves nothing: a rebuilt .exe often has the same length. The row is
            # written only after both files were hashed here, so it ties this .exe to this archive.
            if checksum_row(item) in body.splitlines() and packed.get("size") == stored_zip_size(
                asset["name"], asset["size"]
            ):
                return item
        return None

    def _copy(self, asset: Mapping[str, Any], release_id: str, existing: Mapping[str, Any]) -> Dict[str, str]:
        in_memory = asset["size"] <= self.memory_limit
        with contextlib.nullcontext() if in_memory else temporary_folder() as folder:
            source = self.github.download(self.repo, asset, folder)
            digest = source.sha256
            if cnb_sha256(existing.get(source.name) or {}) == digest:
                return {"name": source.name, "sha256": digest}
            try:
                self.client.upload_asset(self.repo, release_id, source, overwrite=source.name in existing)
                return {"name": source.name, "sha256": digest}
            except HttpStatusError as error:
                if not source.name.lower().endswith(".exe") or error.status not in EXE_REFUSED_STATUSES:
                    raise
                refusal = f"{source.name}: {error}"
            self.log(f"  {source.name} was refused, uploading it inside a ZIP")
            archive = wrap_exe(source)
            self.client.upload_asset(self.repo, release_id, archive, overwrite=archive.name in existing)
            return {
                "exe": source.name, "exe_sha256": digest,
                "zip": archive.name, "zip_sha256": archive.sha256, "refusal": refusal,
            }

    def _verify(
        self, tag: str, final: Mapping[str, Any], body: str,
        assets: Sequence[Mapping[str, Any]], placed: Mapping[str, Optional[Mapping[str, str]]],
    ) -> None:
        present = {asset.get("name"): asset for asset in final.get("assets") or []}
        for asset in assets:
            item = placed[asset["name"]] or {}
            name = item.get("zip") or asset["name"]
            expected = item.get("zip_sha256") or item.get("sha256")
            if name not in present:
                raise BackupError(f"{self.repo} {tag}: {name} is missing on CNB after the upload")
            if cnb_sha256(present[name]) != expected:
                raise BackupError(f"{self.repo} {tag}: {name} has a different or missing SHA-256 on CNB")
        if not same_text(final.get("body"), body):
            raise BackupError(f"{self.repo} {tag}: release notes differ on CNB after the update")


def stored_zip_size(name: str, size: int) -> int:
    """Exact size of the archive written by wrap_exe."""
    return size + 30 + 46 + 22 + 2 * len(name.encode("utf-8"))


# --------------------------------------------------------------------------- command line


def annotate(level: str, message: str) -> None:
    """Prints a GitHub Actions annotation (plain text elsewhere)."""
    text = " ".join(message.split())
    print(f"::{level}::{text}" if os.environ.get("GITHUB_ACTIONS") == "true" else f"{level.upper()}: {text}", flush=True)


def sync_all(repos: Sequence[str], token: str, github: GitHubReader, *, client: Optional[CnbClient] = None) -> int:
    redactor = Redactor()
    redactor.add(token)
    git = Git(token, redactor=redactor)
    client = client or CnbClient(token)

    def log(message: str) -> None:
        print(redactor.scrub(message), flush=True)

    failed = 0
    for repo in repos:
        log(f"{repo}:")
        try:
            result = sync_git(git, repo)
            log(f"  git: {'pushed' if result['pushed'] else 'up to date'}, "
                f"{result['heads']} branch(es), {result['tags']} tag(s)")
            try:
                ReleaseSync(client, github, repo, log).run(result["refs"])
            except PermissionMissing as error:
                annotate("warning", redactor.scrub(f"releases skipped, no release permission: {error}"))
        except Exception as error:  # one repository must not stop the others
            failed += 1
            annotate("error", redactor.scrub(f"{repo}: {type(error).__name__}: {error}"))
    log(f"done: {len(repos) - failed} of {len(repos)} repositories in sync")
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="One-way GitHub -> CNB backup.", allow_abbrev=False)
    parser.add_argument("--repo", choices=["all", *REPOS], default="all", help="repository to sync (default: all)")
    options = parser.parse_args(argv)
    raw_token = os.environ.pop("CNB_SYNC_TOKEN", "")
    if not raw_token.strip():
        annotate("notice", "CNB_SYNC_TOKEN is not configured, nothing to do.")
        return 0
    try:
        token = validate_token(raw_token)
    except BackupError as error:
        annotate("error", str(error))
        return 1
    github = GitHubReader(os.environ.get("GITHUB_TOKEN") or None)
    return sync_all(list(REPOS) if options.repo == "all" else [options.repo], token, github)


if __name__ == "__main__":
    sys.exit(main())
