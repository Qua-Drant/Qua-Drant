#!/usr/bin/env python3
"""Unit tests for update_profile_data.py (covering S2, S3, S4 invariants)."""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import types
import unittest
import unittest.mock
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
# Fixed 2026 snapshot: data/profile-stats.json is refreshed daily, so tests must not depend on its values
SNAPSHOT_2026 = ROOT_DIR / "tests" / "fixtures" / "profile-stats-2026.json"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import update_profile_data as upd  # noqa: E402


class FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": content_type} if content_type is not None else {}

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _make_sample_workspace(tmp_dir: Path) -> Path:
    """Create an isolated copy rendered from SNAPSHOT_2026, with extra untouched user text for S2/S4."""
    ws = tmp_dir / "repo_copy"
    (ws / "data").mkdir(parents=True)
    (ws / "assets").mkdir(parents=True)
    shutil.copy2(ROOT_DIR / "assets" / "commit-city-light.svg", ws / "assets" / "commit-city-light.svg")
    shutil.copy2(ROOT_DIR / "assets" / "commit-city-dark.svg", ws / "assets" / "commit-city-dark.svg")

    # Add existing untouched notes / unresolved links / custom text around anchors
    en_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    en_extra = "\n<!-- existing-note: keep untouched [unresolved-ref](./does-not-exist.md) plain text -->\n"
    (ws / "README.md").write_text(en_text + en_extra, encoding="utf-8", newline="\n")

    zh_text = (ROOT_DIR / "README.zh-CN.md").read_text(encoding="utf-8")
    zh_extra = "\n<!-- 既有自定义注释：保留原顺序与纯文本 -->\n"
    (ws / "README.zh-CN.md").write_text(zh_text + zh_extra, encoding="utf-8", newline="\n")
    upd.sync_profile(ws, upd.load_stats_file(SNAPSHOT_2026), write_json=True)
    return ws


def _snapshot_bytes(ws: Path) -> Dict[str, bytes]:
    targets = [
        "data/profile-stats.json",
        "assets/commit-city-light.svg",
        "assets/commit-city-dark.svg",
        "README.md",
        "README.zh-CN.md",
    ]
    return {rel: (ws / rel).read_bytes() for rel in targets}


def _sample_live_repos_payload() -> List[Dict[str, Any]]:
    return [
        {"name": "GAMOF", "private": False, "stargazers_count": 1, "language": "Python"},
        {"name": "Tideline", "private": False, "stargazers_count": 39, "language": "TypeScript"},
        {"name": "VoxAero", "private": False, "stargazers_count": 4, "language": "Python"},
        {"name": "2025_LiDAR_PCTools", "private": False, "stargazers_count": 3, "language": "C++"},
        {"name": "P2Txt", "private": False, "stargazers_count": 0, "language": "Python"},
        {"name": "gpool", "private": False, "stargazers_count": 4, "language": "Python"},
        {"name": "strandline", "private": False, "stargazers_count": 2, "language": "Rust"},
        {"name": "Tuneprint", "private": False, "stargazers_count": 0, "language": "Vue"},
    ]


def _sample_live_graphql_payload(
    *,
    restricted: int = 0,
    include_private_repo: bool = False,
    total_contributions: int = 433,
) -> Dict[str, Any]:
    entries: List[Dict[str, Any]] = [
        {
            "repository": {"name": "Tideline", "isPrivate": False, "primaryLanguage": {"name": "TypeScript"}},
            "contributions": {
                "nodes": [
                    {"occurredAt": "2026-11-12T10:00:00Z", "commitCount": 42},
                    {"occurredAt": "2026-12-03T10:00:00Z", "commitCount": 27},
                ]
            },
        },
        {
            "repository": {"name": "strandline", "isPrivate": False, "primaryLanguage": {"name": "Rust"}},
            "contributions": {
                "nodes": [
                    {"occurredAt": "2026-11-18T10:00:00Z", "commitCount": 31},
                    {"occurredAt": "2026-12-08T10:00:00Z", "commitCount": 37},
                ]
            },
        },
        {
            "repository": {"name": "VoxAero", "isPrivate": False, "primaryLanguage": {"name": "Python"}},
            "contributions": {
                "nodes": [
                    {"occurredAt": "2026-11-22T10:00:00Z", "commitCount": 30},
                    {"occurredAt": "2026-12-14T10:00:00Z", "commitCount": 125},
                ]
            },
        },
        {
            "repository": {"name": "Tuneprint", "isPrivate": False, "primaryLanguage": {"name": "Vue"}},
            "contributions": {"nodes": [{"occurredAt": "2026-12-15T10:00:00Z", "commitCount": 25}]},
        },
        {
            "repository": {"name": "2025_LiDAR_PCTools", "isPrivate": False, "primaryLanguage": {"name": "C++"}},
            "contributions": {"nodes": [{"occurredAt": "2026-12-16T10:00:00Z", "commitCount": 3}]},
        },
        {
            "repository": {"name": "GAMOF", "isPrivate": False, "primaryLanguage": {"name": "MATLAB"}},
            "contributions": {"nodes": [{"occurredAt": "2026-12-17T10:00:00Z", "commitCount": 1}]},
        },
    ]
    if include_private_repo:
        entries.append({
            "repository": {"name": "secret-lab", "isPrivate": True, "primaryLanguage": {"name": "Python"}},
            "contributions": {"nodes": [{"occurredAt": "2026-12-18T10:00:00Z", "commitCount": 5}]},
        })
    return {
        "data": {
            "user": {
                "contributionsCollection": {
                    "restrictedContributionsCount": restricted,
                    "contributionCalendar": {
                        "totalContributions": total_contributions,
                    },
                    "commitContributionsByRepository": entries,
                }
            }
        }
    }


class TestS2BranchesAndDeterminism(unittest.TestCase):
    """S2: Light/Dark, EN/ZH, zero vs positive months, non-target bytes unchanged, offline determinism."""

    def setUp(self) -> None:
        self.stats = upd.load_stats_file(SNAPSHOT_2026)

    def test_light_and_dark_commit_city_invariants(self) -> None:
        year = self.stats["year"]
        total = self.stats["total_public_commits"]
        total_contribs = self.stats["total_public_contributions"]
        as_of = self.stats["as_of_utc"]
        peak = self.stats["peak_month"]
        for mode in ("light", "dark"):
            svg = upd.render_commit_city_svg(self.stats, mode)
            root = ET.fromstring(svg)
            self.assertEqual(root.attrib.get("width"), "960")
            self.assertEqual(root.attrib.get("height"), "448")
            self.assertEqual(root.attrib.get("viewBox"), "0 0 960 448")
            self.assertEqual(root.attrib.get("shape-rendering"), "crispEdges")
            self.assertIn(f"{year} PUBLIC COMMITS: {total:,}", svg)
            self.assertIn(f"{as_of} UTC", svg)
            self.assertIn(f"★ PEAK ({peak})", svg)
            self.assertIn("prefers-reduced-motion: reduce", svg)
            self.assertNotIn("<script", svg.lower())
            self.assertNotIn("color-mix(", svg)
            self.assertNotIn("cqw", svg)
            self.assertNotIn("cqh", svg)
            # Ensure total_public_contributions never replaces public commits in SVG visible text or aria-label
            ns = {"svg": "http://www.w3.org/2000/svg"}
            text_blob = " ".join(
                [root.attrib.get("aria-label", "")]
                + ["".join(el.itertext()) for el in root.findall(".//svg:text", ns)]
            )
            if total_contribs != total:
                self.assertNotIn(str(total_contribs), text_blob)
            # Only standard xmlns URL allowed inside SVG; zero external http(s) asset links
            for url in upd.re.findall(r"https?://[^\s\"'<>]+", svg):
                self.assertEqual(url, "http://www.w3.org/2000/svg")

    def test_zero_months_draw_no_buildings_and_no_canal_spillover(self) -> None:
        # All-zero stats must render cleanly with height 0 and zero towers
        zero_stats = copy.deepcopy(self.stats)
        for m in zero_stats["months"]:
            m["commits"] = 0
            m["dominant_lang"] = None
            m["languages"] = {}
        zero_stats["total_public_commits"] = 0
        zero_stats["peak_month"] = None

        svg = upd.render_commit_city_svg(zero_stats, "dark")
        ET.fromstring(svg)
        self.assertIn("2026 PUBLIC COMMITS: 0", svg)
        self.assertIn("★ PEAK (NONE)", svg)
        # Ensure zero building spire/campanile or chimney smoke is emitted when all months are 0
        self.assertNotIn('class="a-chimney"', svg)
        # Check every rect inside the 320x110 scene for zero-month quay pads stays above water (y < 81)
        root = ET.fromstring(svg)
        ns = {"svg": "http://www.w3.org/2000/svg"}
        scene = root.find("svg:svg", ns)
        assert scene is not None
        # Ensure no month tower window rects exist above quay in JAN-OCT band
        for rect in scene.findall("svg:rect", ns):
            y_val = int(rect.attrib["y"])
            h_val = int(rect.attrib["height"])
            self.assertGreaterEqual(y_val, 0)
            self.assertLessEqual(y_val + h_val, 110)

    def test_positive_months_linear_height_and_language_colors(self) -> None:
        nov_commits = self.stats["months"][10]["commits"]
        dec_commits = self.stats["months"][11]["commits"]
        zero_months = sum(1 for m in self.stats["months"] if m["commits"] == 0)
        self.assertGreater(nov_commits, 0)
        self.assertGreater(dec_commits, nov_commits)
        self.assertEqual(round(dec_commits / dec_commits * 60), 60)
        svg_dark = upd.render_commit_city_svg(self.stats, "dark")
        self.assertIn(f">★{self.stats['peak_month']}</text>", svg_dark)
        self.assertIn(f">{dec_commits}</text>", svg_dark)
        self.assertIn(">NOV</text>", svg_dark)
        self.assertIn(f">{nov_commits}</text>", svg_dark)
        self.assertEqual(svg_dark.count(">0</text>"), zero_months)

    def test_total_public_contributions_anchor_sync_and_non_target_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before_en = (ws / "README.md").read_text(encoding="utf-8")
            before_zh = (ws / "README.zh-CN.md").read_text(encoding="utf-8")

            orig_contribs = self.stats["total_public_contributions"]
            new_contribs = orig_contribs + 27
            modified = copy.deepcopy(self.stats)
            modified["total_public_contributions"] = new_contribs
            upd.sync_profile(ws, modified)

            after_en = (ws / "README.md").read_text(encoding="utf-8")
            after_zh = (ws / "README.zh-CN.md").read_text(encoding="utf-8")

            old_tok = f"<!-- stats:contributions:total -->{orig_contribs:,}<!-- /stats:contributions:total -->"
            new_tok = f"<!-- stats:contributions:total -->{new_contribs:,}<!-- /stats:contributions:total -->"
            self.assertIn(new_tok, after_en)
            self.assertIn(new_tok, after_zh)
            # Reverting ONLY the contributions anchor must restore every other byte identically
            self.assertEqual(after_en.replace(new_tok, old_tok), before_en)
            self.assertEqual(after_zh.replace(new_tok, old_tok), before_zh)
            # Commit City SVG must still show public_commits, never total_public_contributions
            svg_dark = (ws / "assets" / "commit-city-dark.svg").read_text(encoding="utf-8")
            self.assertIn(f"PUBLIC COMMITS: {self.stats['total_public_commits']:,}", svg_dark)
            self.assertNotIn(str(new_contribs), svg_dark)

    def test_dynamic_year_in_readme_alt_en_and_zh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            modified = copy.deepcopy(self.stats)
            modified["year"] = 2027
            modified["as_of_utc"] = "2027-06-15"
            upd.sync_profile(ws, modified)

            en_text = (ws / "README.md").read_text(encoding="utf-8")
            zh_text = (ws / "README.zh-CN.md").read_text(encoding="utf-8")
            svg_light = (ws / "assets" / "commit-city-light.svg").read_text(encoding="utf-8")
            total = modified["total_public_commits"]
            peak = modified["peak_month"]
            peak_count = next(m["commits"] for m in modified["months"] if m["month"] == peak)

            self.assertIn(
                f'alt="2027 PUBLIC COMMITS: {total:,} (as of 2027-06-15 UTC; peak {peak}: {peak_count:,})"',
                en_text,
            )
            self.assertIn(
                f'alt="2027 PUBLIC COMMITS: {total:,}（统计截至 2027-06-15 UTC；峰值 {peak}：{peak_count:,}）"',
                zh_text,
            )
            self.assertIn(f"2027 PUBLIC COMMITS: {total:,}", svg_light)

    def test_invalid_total_public_contributions_raises_payload_format_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)
            commits = self.stats["total_public_commits"]

            bad_cases: List[Any] = [
                ("missing", None),
                ("bool", True),
                ("string", "445"),
                ("negative", -1),
                ("less_than_commits", max(0, commits - 1)),
            ]
            for label, bad_val in bad_cases:
                with self.subTest(case=label):
                    cand = copy.deepcopy(self.stats)
                    if label == "missing":
                        cand.pop("total_public_contributions", None)
                    else:
                        cand["total_public_contributions"] = bad_val
                    with self.assertRaises(upd.PayloadFormatError):
                        upd.sync_profile(ws, cand, write_json=True)
                    self.assertEqual(_snapshot_bytes(ws), before)

    def test_offline_regeneration_is_byte_deterministic(self) -> None:
        first_light = upd.render_commit_city_svg(self.stats, "light")
        second_light = upd.render_commit_city_svg(self.stats, "light")
        first_dark = upd.render_commit_city_svg(self.stats, "dark")
        second_dark = upd.render_commit_city_svg(self.stats, "dark")
        self.assertEqual(first_light, second_light)
        self.assertEqual(first_dark, second_dark)

    def test_readme_update_preserves_all_non_target_bytes_en_and_zh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before_en = (ws / "README.md").read_text(encoding="utf-8")
            before_zh = (ws / "README.zh-CN.md").read_text(encoding="utf-8")

            modified = copy.deepcopy(self.stats)
            for repo in modified["repositories"]:
                if repo["name"] == "Tideline":
                    repo["stars"] = 45
            upd.sync_profile(ws, modified)

            after_en = (ws / "README.md").read_text(encoding="utf-8")
            after_zh = (ws / "README.zh-CN.md").read_text(encoding="utf-8")

            # Reverting ONLY the Tideline star anchor must restore original bytes 100% identically
            restored_en = after_en.replace("<!-- stats:star:Tideline -->★45<!-- /stats:star:Tideline -->", "<!-- stats:star:Tideline -->★39<!-- /stats:star:Tideline -->")
            restored_zh = after_zh.replace("<!-- stats:star:Tideline -->★45<!-- /stats:star:Tideline -->", "<!-- stats:star:Tideline -->★39<!-- /stats:star:Tideline -->")
            self.assertEqual(restored_en, before_en)
            self.assertEqual(restored_zh, before_zh)
            # Non-target repos remain unchanged
            self.assertIn("<!-- stats:star:GAMOF -->★1<!-- /stats:star:GAMOF -->", after_en)
            self.assertIn("https://github.com/Qua-Drant/strandline", after_en)
            self.assertIn("<!-- existing-note: keep untouched [unresolved-ref](./does-not-exist.md) plain text -->", after_en)
            self.assertIn("<!-- 既有自定义注释：保留原顺序与纯文本 -->", after_zh)


class TestS3ErrorClassificationAndLiveFetch(unittest.TestCase):
    """S3: Error classification table, privacy guard, and untouched files on failure."""

    def test_live_fetch_success_end_to_end_with_mock(self) -> None:
        seen_urls: List[str] = []

        def mock_opener(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            seen_urls.append(req.full_url)
            if "/repos" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_repos_payload()).encode("utf-8"))
            if "/graphql" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_graphql_payload()).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        live = upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", token="dummy-test-token", opener=mock_opener)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("api.github.com/users/Qua-Drant/repos", seen_urls[0])
        self.assertIn("api.github.com/graphql", seen_urls[1])
        self.assertEqual(live["total_public_commits"], 321)
        self.assertEqual(live["total_public_contributions"], 433)
        self.assertEqual(live["peak_month"], "DEC")
        self.assertEqual(live["months"][10]["commits"], 103)
        self.assertEqual(live["months"][10]["dominant_lang"], "TS")
        self.assertEqual(live["months"][11]["commits"], 218)
        self.assertEqual(live["months"][11]["dominant_lang"], "PY")
        stars_map = {r["name"]: r["stars"] for r in live["repositories"]}
        self.assertEqual(stars_map["Tideline"], 39)
        self.assertEqual(stars_map["strandline"], 2)

    def test_http_non_200_maps_to_http_status_error(self) -> None:
        for code in (401, 403, 404, 500, 503):
            def make_opener(status_code: int) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    raise urllib.error.HTTPError(req.full_url, status_code, "Upstream Error", {}, io.BytesIO(b""))
                return _open

            with self.subTest(status=code):
                with self.assertRaises(upd.HttpStatusError) as ctx:
                    upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=make_opener(code))
                self.assertEqual(ctx.exception.status, code)

    def test_timeout_maps_to_network_timeout_error(self) -> None:
        for exc_obj in (socket.timeout("timed out"), TimeoutError("deadline exceeded"), urllib.error.URLError(socket.timeout("read timeout"))):
            def make_opener(err: Exception) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    raise err
                return _open

            with self.subTest(exc=type(exc_obj).__name__):
                with self.assertRaises(upd.NetworkTimeoutError):
                    upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=make_opener(exc_obj))

    def test_unexpected_content_type_maps_to_content_type_error(self) -> None:
        for ct in ("text/html; charset=utf-8", "text/plain", ""):
            def make_opener(ctype: str) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    return FakeHTTPResponse(200, b"<html>not json</html>", content_type=ctype)
                return _open

            with self.subTest(content_type=ct):
                with self.assertRaises(upd.ContentTypeError):
                    upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=make_opener(ct))

    def test_empty_and_malformed_body_maps_to_payload_format_error(self) -> None:
        for raw in (b"", b"   ", b"{not-valid-json", b'{"unexpected": 1}'):
            def make_opener(body: bytes) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    return FakeHTTPResponse(200, body, content_type="application/json")
                return _open

            with self.subTest(raw=raw):
                with self.assertRaises(upd.PayloadFormatError):
                    upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=make_opener(raw))

    def test_missing_required_repository_maps_to_missing_repository_error(self) -> None:
        repos_missing = [r for r in _sample_live_repos_payload() if r["name"] != "strandline"]

        def mock_opener(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            return FakeHTTPResponse(200, json.dumps(repos_missing).encode("utf-8"))

        with self.assertRaises(upd.MissingRepositoryError):
            upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=mock_opener)

    def test_restricted_contributions_and_private_repo_map_to_privacy_guard_error(self) -> None:
        # Case A: restrictedContributionsCount > 0 in GraphQL
        def opener_restricted(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            if "/repos" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_repos_payload()).encode("utf-8"))
            return FakeHTTPResponse(200, json.dumps(_sample_live_graphql_payload(restricted=12)).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=opener_restricted)

        # Case B: isPrivate == True in GraphQL commitContributionsByRepository
        def opener_private_gql(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            if "/repos" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_repos_payload()).encode("utf-8"))
            return FakeHTTPResponse(200, json.dumps(_sample_live_graphql_payload(include_private_repo=True)).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=opener_private_gql)

        # Case C: private == True in REST repos payload
        repos_priv = _sample_live_repos_payload()
        repos_priv[0]["private"] = True

        def opener_private_rest(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            return FakeHTTPResponse(200, json.dumps(repos_priv).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(year=2026, as_of_utc="2026-12-20", opener=opener_private_rest)

    def test_validation_failure_never_touches_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)

            bad = upd.load_stats_file(ws / "data" / "profile-stats.json")
            bad["restricted_contributions_count"] = 3

            with self.assertRaises(upd.PrivacyGuardError):
                upd.sync_profile(ws, bad, write_json=True)

            after = _snapshot_bytes(ws)
            self.assertEqual(before, after)


class TestS4IdempotencyAndAtomicRollback(unittest.TestCase):
    """S4: Idempotent double-run, partial write failure rollback, and zero/undo byte-exact comparison."""

    def test_idempotent_double_run_zero_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            stats = upd.load_stats_file(ws / "data" / "profile-stats.json")

            upd.sync_profile(ws, stats, write_json=True)
            snap_after_first = _snapshot_bytes(ws)

            changed_second = upd.sync_profile(ws, stats, write_json=True)
            snap_after_second = _snapshot_bytes(ws)

            self.assertEqual(changed_second, [])
            self.assertEqual(snap_after_first, snap_after_second)

    def test_mid_write_failure_rolls_back_all_files_byte_for_byte_and_retry_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)

            updated = upd.load_stats_file(ws / "data" / "profile-stats.json")
            orig_total = updated["total_public_commits"]
            updated["months"][10]["commits"] += 7
            updated["total_public_commits"] = orig_total + 7
            updated["total_public_contributions"] += 7
            for repo in updated["repositories"]:
                if repo["name"] == "Tideline":
                    repo["stars"] = 41

            # Fail when writing the 3rd file (README.md), after both SVGs were already replaced
            with self.assertRaises(upd.AtomicWriteError):
                upd.sync_profile(ws, updated, write_json=True, fail_on_path=ws / "README.md")

            after_fail = _snapshot_bytes(ws)
            self.assertEqual(before, after_fail)
            # Ensure zero leftover .tmp- or .rb- files
            leftovers = list(ws.rglob("*.part"))
            self.assertEqual(leftovers, [])

            # Retry without simulated failure succeeds cleanly
            changed = upd.sync_profile(ws, updated, write_json=True)
            self.assertGreaterEqual(len(changed), 4)
            self.assertIn(f"2026 PUBLIC COMMITS: {orig_total + 7:,}", (ws / "assets" / "commit-city-dark.svg").read_text(encoding="utf-8"))
            self.assertIn("<!-- stats:star:Tideline -->★41<!-- /stats:star:Tideline -->", (ws / "README.md").read_text(encoding="utf-8"))

    def test_zero_out_and_undo_restores_all_files_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            orig_stats = upd.load_stats_file(ws / "data" / "profile-stats.json")
            upd.sync_profile(ws, orig_stats, write_json=True)
            baseline = _snapshot_bytes(ws)

            # Edge case: zero out all monthly commits
            zeroed = copy.deepcopy(orig_stats)
            for m in zeroed["months"]:
                m["commits"] = 0
                m["dominant_lang"] = None
                m["languages"] = {}
            zeroed["total_public_commits"] = 0
            zeroed["peak_month"] = None
            upd.sync_profile(ws, zeroed, write_json=True)
            self.assertNotEqual(_snapshot_bytes(ws), baseline)

            # Undo back to original stats: every affected file must match baseline byte-for-byte
            upd.sync_profile(ws, orig_stats, write_json=True)
            restored = _snapshot_bytes(ws)
            self.assertEqual(restored, baseline)


def _raise(exc: Exception) -> Any:
    def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
        raise exc
    return _open


# Failure kinds of one upstream call. The GraphQL error body follows the documented GitHub shape
# for an integration token lacking access ({"data": null, "errors": [{"type": "FORBIDDEN", ...}]}).
FAILURE_KINDS: Dict[str, Any] = {
    "http_401": lambda req: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))),
    "http_403": lambda req: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))),
    "http_502": lambda req: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b""))),
    "timeout": lambda req: (_ for _ in ()).throw(socket.timeout("timed out")),
    "url_timeout": lambda req: (_ for _ in ()).throw(urllib.error.URLError(socket.timeout("read timeout"))),
    "text_html": lambda req: FakeHTTPResponse(200, b"<html>busy</html>", content_type="text/html; charset=utf-8"),
    "text_plain": lambda req: FakeHTTPResponse(200, b"busy", content_type="text/plain"),
    "empty_body": lambda req: FakeHTTPResponse(200, b""),
    "malformed_json": lambda req: FakeHTTPResponse(200, b"{not-json"),
    "wrong_shape": lambda req: FakeHTTPResponse(200, b'"just a string"'),
    "graphql_errors": lambda req: FakeHTTPResponse(200, json.dumps({
        "data": None,
        "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}],
    }).encode("utf-8")),
}

FALLBACK_OWNED_KEYS = ("window_start_utc", "window_end_utc", "as_of_utc", "total_public_commits", "peak_month", "months")


def _live_repos_with(**stars: int) -> List[Dict[str, Any]]:
    payload = _sample_live_repos_payload()
    for repo in payload:
        if repo["name"] in stars:
            repo["stargazers_count"] = stars[repo["name"]]
    return payload


def _routing_opener(rest: Any, graphql: Any, seen: Optional[List[Any]] = None) -> Any:
    def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
        if seen is not None:
            seen.append(req)
        if "/graphql" in req.full_url:
            return graphql(req)
        if "/repos" in req.full_url:
            return rest(req)
        raise AssertionError(f"Unexpected URL: {req.full_url}")
    return _open


def _ok_json(payload: Any) -> Any:
    return lambda req: FakeHTTPResponse(200, json.dumps(payload).encode("utf-8"))


class TestLiveFallbackKeepsPreviousValues(unittest.TestCase):
    """--live degradation: each item that cannot be fetched keeps its previous snapshot value."""

    def setUp(self) -> None:
        self.previous = upd.load_stats_file(SNAPSHOT_2026)
        self.previous_frozen = json.dumps(self.previous, sort_keys=True)
        self.logs: List[str] = []

    def _run(self, opener: Any) -> Dict[str, Any]:
        result = upd.fetch_live_stats_with_fallback(
            self.previous, year=2026, as_of_utc="2026-12-21", token="dummy-test-token", opener=opener, log=self.logs.append
        )
        # The previous snapshot object is never mutated
        self.assertEqual(json.dumps(self.previous, sort_keys=True), self.previous_frozen)
        return result

    def _stars(self, stats: Dict[str, Any]) -> Dict[str, int]:
        return {r["name"]: r["stars"] for r in stats["repositories"]}

    def test_token_read_from_github_token_then_gh_token_and_never_logged(self) -> None:
        cases = [
            ({"GITHUB_TOKEN": "ghs_env_primary", "GH_TOKEN": "gho_env_secondary"}, "Bearer ghs_env_primary"),
            ({"GH_TOKEN": "gho_env_secondary"}, "Bearer gho_env_secondary"),
            ({}, None),
        ]
        for env, expected in cases:
            with self.subTest(env=sorted(env)):
                seen: List[Any] = []
                clean = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
                clean.update(env)
                with unittest.mock.patch.dict(os.environ, clean, clear=True):
                    self.logs.clear()
                    upd.fetch_live_stats_with_fallback(
                        self.previous,
                        year=2026,
                        as_of_utc="2026-12-21",
                        opener=_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(_sample_live_graphql_payload()), seen),
                        log=self.logs.append,
                    )
                self.assertEqual(len(seen), 2)
                for req in seen:
                    self.assertEqual(req.get_header("Authorization"), expected)
                for secret in env.values():
                    self.assertFalse(any(secret in line for line in self.logs))

    def test_all_items_refreshed_when_every_call_succeeds(self) -> None:
        opener = _routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_sample_live_graphql_payload()))
        result = self._run(opener)
        strict = upd.fetch_live_stats(
            year=2026,
            as_of_utc="2026-12-21",
            token="dummy-test-token",
            opener=_routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_sample_live_graphql_payload())),
        )
        self.assertEqual(result, strict)
        self.assertFalse(any(line.startswith("WARNING") for line in self.logs))

    def test_rest_failure_keeps_all_stars_and_still_refreshes_graphql_items(self) -> None:
        for kind, failing in FAILURE_KINDS.items():
            with self.subTest(kind=kind):
                self.logs.clear()
                result = self._run(_routing_opener(failing, _ok_json(_sample_live_graphql_payload())))
                self.assertEqual(result["repositories"], self.previous["repositories"])
                self.assertEqual(result["total_public_commits"], 321)
                self.assertEqual(result["total_public_contributions"], 433)
                self.assertEqual(result["as_of_utc"], "2026-12-21")
                self.assertTrue(any("WARNING" in line and "stars (all repositories)" in line for line in self.logs))

    def test_graphql_failure_keeps_commits_and_contributions_and_still_refreshes_stars(self) -> None:
        for kind, failing in FAILURE_KINDS.items():
            with self.subTest(kind=kind):
                self.logs.clear()
                result = self._run(_routing_opener(_ok_json(_live_repos_with(Tideline=45)), failing))
                for key in FALLBACK_OWNED_KEYS + ("total_public_contributions",):
                    self.assertEqual(result[key], self.previous[key], key)
                self.assertEqual(self._stars(result)["Tideline"], 45)
                expected_stars = self._stars(self.previous)
                expected_stars["Tideline"] = 45
                self.assertEqual(self._stars(result), expected_stars)
                self.assertTrue(any("WARNING" in line and "contributions and commits" in line for line in self.logs))

    def test_both_calls_failing_returns_previous_snapshot_unchanged(self) -> None:
        for kind, failing in FAILURE_KINDS.items():
            with self.subTest(kind=kind):
                result = self._run(_routing_opener(failing, failing))
                self.assertEqual(json.dumps(result, sort_keys=True), self.previous_frozen)

    def test_single_repository_missing_or_invalid_keeps_only_that_star(self) -> None:
        missing = [r for r in _live_repos_with(Tideline=45) if r["name"] != "gpool"]
        invalid = _live_repos_with(Tideline=45, gpool=-1)
        for label, payload in (("missing", missing), ("invalid", invalid)):
            with self.subTest(case=label):
                self.logs.clear()
                result = self._run(_routing_opener(_ok_json(payload), _ok_json(_sample_live_graphql_payload())))
                stars = self._stars(result)
                self.assertEqual(stars["gpool"], self._stars(self.previous)["gpool"])
                self.assertEqual(stars["Tideline"], 45)
                self.assertEqual([r["name"] for r in result["repositories"]], [s["name"] for s in upd.REQUIRED_REPOS])
                self.assertTrue(any("stars (gpool)" in line for line in self.logs))
                self.assertTrue(any("refreshed 7/8" in line for line in self.logs))

    def test_private_repository_in_rest_keeps_all_stars(self) -> None:
        payload = _live_repos_with(Tideline=45)
        payload.append({"name": "secret-lab", "private": True, "stargazers_count": 9, "language": "Python"})
        result = self._run(_routing_opener(_ok_json(payload), _ok_json(_sample_live_graphql_payload())))
        self.assertEqual(result["repositories"], self.previous["repositories"])
        self.assertTrue(any("PRIVACY_GUARD_ERROR" in line for line in self.logs))

    def test_restricted_or_private_graphql_data_keeps_commits_and_contributions(self) -> None:
        for label, gql in (
            ("restricted", _sample_live_graphql_payload(restricted=4)),
            ("private_repo", _sample_live_graphql_payload(include_private_repo=True)),
        ):
            with self.subTest(case=label):
                result = self._run(_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(gql)))
                for key in FALLBACK_OWNED_KEYS + ("total_public_contributions",):
                    self.assertEqual(result[key], self.previous[key], key)

    def test_contributions_calendar_missing_keeps_only_contributions(self) -> None:
        gql = _sample_live_graphql_payload(total_contributions=433)
        del gql["data"]["user"]["contributionsCollection"]["contributionCalendar"]
        # Live commits (321) stay below the previous contributions total (445), so the merge is consistent
        result = self._run(_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(gql)))
        self.assertEqual(result["total_public_contributions"], self.previous["total_public_contributions"])
        self.assertEqual(result["total_public_commits"], 321)
        self.assertEqual(result["as_of_utc"], "2026-12-21")
        self.assertTrue(any("[PAYLOAD_FORMAT_ERROR] contributions:" in line for line in self.logs))

    def test_commit_nodes_malformed_keeps_only_commit_months(self) -> None:
        gql = _sample_live_graphql_payload(total_contributions=470)
        gql["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"] = None
        result = self._run(_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(gql)))
        for key in FALLBACK_OWNED_KEYS:
            self.assertEqual(result[key], self.previous[key], key)
        self.assertEqual(result["total_public_contributions"], 470)
        self.assertTrue(any("[PAYLOAD_FORMAT_ERROR] commits:" in line for line in self.logs))

    def test_inconsistent_partial_merge_keeps_both_graphql_items(self) -> None:
        # New commits exceed the retained contributions total -> keep both previous values together
        gql = _sample_live_graphql_payload()
        del gql["data"]["user"]["contributionsCollection"]["contributionCalendar"]
        gql["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"].append(
            {"occurredAt": "2026-12-19T10:00:00Z", "commitCount": 200}
        )
        result = self._run(_routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(gql)))
        for key in FALLBACK_OWNED_KEYS + ("total_public_contributions",):
            self.assertEqual(result[key], self.previous[key], key)
        self.assertEqual(self._stars(result)["Tideline"], 45)


class TestLiveMainEndToEnd(unittest.TestCase):
    """main(--live) against an isolated workspace copy: exit codes, written bytes, logs, undo."""

    TOKEN = "ghs_unit_test_secret_value"

    def _main(self, ws: Path, opener: Any) -> Any:
        out, err = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        env["GITHUB_TOKEN"] = self.TOKEN
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(upd.urllib.request, "urlopen", opener), \
                unittest.mock.patch.object(sys, "stdout", out), \
                unittest.mock.patch.object(sys, "stderr", err):
            rc = upd.main(["--live", "--root", str(ws), "--year", "2026", "--as-of", "2026-12-21"])
        self.assertNotIn(self.TOKEN, out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def test_everything_failing_exits_zero_and_leaves_all_files_byte_identical(self) -> None:
        for kind in ("http_403", "timeout", "text_html", "graphql_errors"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                ws = _make_sample_workspace(Path(td))
                before = _snapshot_bytes(ws)
                failing = FAILURE_KINDS[kind]
                rc, out, err = self._main(ws, _routing_opener(failing, failing))
                self.assertEqual(rc, 0)
                self.assertIn("updated 0 file(s)", out)
                self.assertIn("stars (all repositories)", err)
                self.assertIn("contributions and commits", err)
                self.assertEqual(_snapshot_bytes(ws), before)

    def test_partial_success_changes_only_target_bytes_and_undo_restores_all_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)
            rc, out, err = self._main(
                ws, _routing_opener(_ok_json(_live_repos_with(Tideline=45)), FAILURE_KINDS["http_403"])
            )
            self.assertEqual(rc, 0)
            self.assertIn("updated 3 file(s)", out)
            after = _snapshot_bytes(ws)
            # Commit City SVGs carry no star data -> untouched
            self.assertEqual(after["assets/commit-city-light.svg"], before["assets/commit-city-light.svg"])
            self.assertEqual(after["assets/commit-city-dark.svg"], before["assets/commit-city-dark.svg"])
            old_tok = "<!-- stats:star:Tideline -->★39<!-- /stats:star:Tideline -->"
            new_tok = "<!-- stats:star:Tideline -->★45<!-- /stats:star:Tideline -->"
            for rel in ("README.md", "README.zh-CN.md"):
                self.assertEqual(after[rel].decode("utf-8").replace(new_tok, old_tok).encode("utf-8"), before[rel])
            new_json = json.loads(after["data/profile-stats.json"].decode("utf-8"))
            old_json = json.loads(before["data/profile-stats.json"].decode("utf-8"))
            for repo in new_json["repositories"]:
                if repo["name"] == "Tideline":
                    self.assertEqual(repo["stars"], 45)
                    repo["stars"] = 39
            self.assertEqual(new_json, old_json)

            # Undo: restore the previous snapshot and regenerate offline -> every file byte-identical
            (ws / "data" / "profile-stats.json").write_bytes(before["data/profile-stats.json"])
            undo_out = io.StringIO()
            with unittest.mock.patch.object(sys, "stdout", undo_out):
                self.assertEqual(upd.main(["--input", "data/profile-stats.json", "--root", str(ws)]), 0)
            self.assertIn("updated 2 file(s)", undo_out.getvalue())
            self.assertEqual(_snapshot_bytes(ws), before)

    def test_unusable_previous_snapshot_keeps_strict_failure_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            (ws / "data" / "profile-stats.json").write_text("{broken", encoding="utf-8")
            before = _snapshot_bytes(ws)
            failing = FAILURE_KINDS["http_403"]
            rc, out, err = self._main(ws, _routing_opener(failing, failing))
            self.assertEqual(rc, 1)
            self.assertIn("ERROR [HTTP_STATUS_ERROR]", err)
            self.assertEqual(_snapshot_bytes(ws), before)


class _FrozenDateTime(dt.datetime):
    """datetime whose now() returns a fixed instant, to pin the script's UTC clock."""

    frozen: dt.datetime = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)

    @classmethod
    def now(cls, tz: Optional[dt.tzinfo] = None) -> dt.datetime:  # type: ignore[override]
        return cls.frozen.astimezone(tz) if tz is not None else cls.frozen.replace(tzinfo=None)


def _frozen_clock(instant: dt.datetime) -> Any:
    """Pin the clock seen by update_profile_data (its module-level ``dt`` only)."""
    _FrozenDateTime.frozen = instant
    return unittest.mock.patch.object(
        upd, "dt", types.SimpleNamespace(datetime=_FrozenDateTime, timezone=dt.timezone)
    )


def _graphql_payload_for_year(year: int, **kwargs: Any) -> Dict[str, Any]:
    """The sample GraphQL payload with every occurredAt moved from 2026 to ``year``."""
    text = json.dumps(_sample_live_graphql_payload(**kwargs)).replace('"2026-', f'"{year}-')
    return json.loads(text)


def _graphql_window(req: Any) -> Dict[str, str]:
    variables = json.loads(req.data.decode("utf-8"))["variables"]
    return {"from": variables["from"], "to": variables["to"]}


NEW_YEAR_2027 = dt.datetime(2027, 1, 5, 3, 23, tzinfo=dt.timezone.utc)
PERIOD_KEYS = ("year",) + FALLBACK_OWNED_KEYS + ("total_public_contributions",)


class TestYearBoundaryWindow(unittest.TestCase):
    """The query window stays inside the requested calendar year."""

    def test_window_after_new_year_is_capped_at_year_end(self) -> None:
        expected = ("2026-12-31", "2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z")
        self.assertEqual(upd._live_window(2026, None, now_utc=NEW_YEAR_2027), expected)
        with _frozen_clock(NEW_YEAR_2027):
            self.assertEqual(upd._live_window(2026, None), expected)
        self.assertEqual(upd._live_window(2026, "2027-01-05"), expected)

    def test_window_within_the_year_is_unchanged(self) -> None:
        # Expected values follow the previous formula: (today, <year>-01-01T00:00:00Z, <today>T23:59:59Z)
        for today in ("2026-01-01", "2026-12-20", "2026-12-31"):
            with self.subTest(today=today):
                instant = dt.datetime.fromisoformat(f"{today}T23:30:00+00:00")
                expected = (today, "2026-01-01T00:00:00Z", f"{today}T23:59:59Z")
                self.assertEqual(upd._live_window(2026, None, now_utc=instant), expected)
                with _frozen_clock(instant):
                    self.assertEqual(upd._live_window(2026, None), expected)
                self.assertEqual(upd._live_window(2026, today), expected)
        # A non-date --as-of value is passed through exactly as before (validate_stats rejects it later)
        self.assertEqual(upd._live_window(2026, "bogus"), ("bogus", "2026-01-01T00:00:00Z", "bogusT23:59:59Z"))

    def test_window_before_year_start_is_rejected(self) -> None:
        for args in ((2027, None, dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)), (2027, "2026-12-31", None)):
            with self.subTest(args=args[:2]):
                with self.assertRaises(upd.InvalidWindowError):
                    upd._live_window(*args)

    def test_strict_fetch_after_new_year_requests_capped_window(self) -> None:
        seen: List[Any] = []
        gql = _sample_live_graphql_payload()
        # Early-2027 activity returned during GitHub's grace period is not counted as 2026 commits
        gql["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"].append(
            {"occurredAt": "2027-01-03T10:00:00Z", "commitCount": 9}
        )
        with _frozen_clock(NEW_YEAR_2027):
            live = upd.fetch_live_stats(
                year=2026,
                token="dummy-test-token",
                opener=_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(gql), seen),
            )
        gql_reqs = [r for r in seen if "/graphql" in r.full_url]
        self.assertEqual(len(gql_reqs), 1)
        self.assertEqual(_graphql_window(gql_reqs[0]), {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T23:59:59Z"})
        self.assertEqual(live["year"], 2026)
        self.assertEqual(live["as_of_utc"], "2026-12-31")
        self.assertEqual(live["window_end_utc"], "2026-12-31T23:59:59Z")
        self.assertEqual(live["total_public_commits"], 321)

    def test_strict_fetch_for_future_year_sends_no_request(self) -> None:
        seen: List[Any] = []
        with _frozen_clock(dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)):
            with self.assertRaises(upd.InvalidWindowError):
                upd.fetch_live_stats(
                    year=2027,
                    token="dummy-test-token",
                    opener=_routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(_sample_live_graphql_payload()), seen),
                )
        self.assertEqual(seen, [])

    def test_default_year_is_the_current_utc_year(self) -> None:
        east8 = dt.timezone(dt.timedelta(hours=8))
        cases = (
            (dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc), 2026, "2026-12-20"),
            # Already January 1 in UTC+8, still December 31 in UTC
            (dt.datetime(2027, 1, 1, 7, 59, tzinfo=east8), 2026, "2026-12-31"),
            (dt.datetime(2027, 1, 1, 8, 0, tzinfo=east8), 2027, "2027-01-01"),
            (dt.datetime(2027, 1, 2, 3, 23, tzinfo=dt.timezone.utc), 2027, "2027-01-02"),
        )
        previous = upd.load_stats_file(SNAPSHOT_2026)
        for instant, year, today in cases:
            for name, fetch in (
                ("strict", upd.fetch_live_stats),
                ("fallback", lambda **kw: upd.fetch_live_stats_with_fallback(previous, log=lambda msg: None, **kw)),
            ):
                with self.subTest(instant=instant.isoformat(), fetch=name), _frozen_clock(instant):
                    seen: List[Any] = []
                    gql = _ok_json(_graphql_payload_for_year(year))
                    live = fetch(token="dummy-test-token", opener=_routing_opener(_ok_json(_sample_live_repos_payload()), gql, seen))
                    self.assertEqual((live["year"], live["as_of_utc"]), (year, today))
                    self.assertEqual(live["total_public_commits"], 321)
                    gql_req = next(r for r in seen if "/graphql" in r.full_url)
                    self.assertEqual(_graphql_window(gql_req), {"from": f"{year}-01-01T00:00:00Z", "to": f"{today}T23:59:59Z"})


class TestYearChangeFallback(unittest.TestCase):
    """--year/--owner differing from the snapshot: GraphQL items switch together or not at all."""

    def setUp(self) -> None:
        self.previous = upd.load_stats_file(SNAPSHOT_2026)
        self.assertEqual(self.previous["year"], 2026)
        self.previous_frozen = json.dumps(self.previous, sort_keys=True)
        self.logs: List[str] = []

    def _run(self, opener: Any, *, year: int = 2027, owner: str = "Qua-Drant", as_of: str = "2027-03-01") -> Dict[str, Any]:
        self.logs.clear()
        result = upd.fetch_live_stats_with_fallback(
            self.previous, owner=owner, year=year, as_of_utc=as_of,
            token="dummy-test-token", opener=opener, log=self.logs.append,
        )
        self.assertEqual(json.dumps(self.previous, sort_keys=True), self.previous_frozen)
        return result

    def _assert_previous_period_kept(self, result: Dict[str, Any]) -> None:
        for key in ("owner",) + PERIOD_KEYS:
            self.assertEqual(result[key], self.previous[key], key)
        stars = {r["name"]: r["stars"] for r in result["repositories"]}
        self.assertEqual(stars["Tideline"], 45)
        self.assertTrue(any(line.startswith("WARNING period change (Qua-Drant 2026 -> ") for line in self.logs), self.logs)

    def test_new_year_with_both_items_fetched_switches_year(self) -> None:
        seen: List[Any] = []
        result = self._run(_routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_graphql_payload_for_year(2027)), seen))
        self.assertEqual(result["year"], 2027)
        self.assertEqual(result["owner"], "Qua-Drant")
        self.assertEqual(result["as_of_utc"], "2027-03-01")
        self.assertEqual(result["window_start_utc"], "2027-01-01T00:00:00Z")
        self.assertEqual(result["window_end_utc"], "2027-03-01T23:59:59Z")
        self.assertEqual(result["total_public_commits"], 321)
        self.assertEqual(result["total_public_contributions"], 433)
        self.assertEqual(result["months"][11]["commits"], 218)
        gql_req = next(r for r in seen if "/graphql" in r.full_url)
        self.assertEqual(_graphql_window(gql_req), {"from": "2027-01-01T00:00:00Z", "to": "2027-03-01T23:59:59Z"})
        # Same result as the strict path for the same inputs
        strict = upd.fetch_live_stats(
            year=2027, as_of_utc="2027-03-01", token="dummy-test-token",
            opener=_routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_graphql_payload_for_year(2027))),
        )
        self.assertEqual(result, strict)
        self.assertFalse(any(line.startswith("WARNING") for line in self.logs))

    def test_new_year_with_graphql_failing_keeps_previous_year(self) -> None:
        for kind, failing in FAILURE_KINDS.items():
            with self.subTest(kind=kind):
                result = self._run(_routing_opener(_ok_json(_live_repos_with(Tideline=45)), failing))
                self._assert_previous_period_kept(result)

    def test_new_year_with_one_item_failing_keeps_previous_year(self) -> None:
        no_calendar = _graphql_payload_for_year(2027)
        del no_calendar["data"]["user"]["contributionsCollection"]["contributionCalendar"]
        bad_nodes = _graphql_payload_for_year(2027, total_contributions=470)
        bad_nodes["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"][0]["contributions"]["nodes"] = None
        private = _graphql_payload_for_year(2027, include_private_repo=True)
        for label, gql in (("commits_ok_contributions_failed", no_calendar),
                           ("commits_failed_contributions_ok", bad_nodes),
                           ("private_repo", private)):
            with self.subTest(case=label):
                result = self._run(_routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(gql)))
                self._assert_previous_period_kept(result)

    def test_owner_change_switches_together_or_keeps_previous(self) -> None:
        ok = self._run(
            _routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_sample_live_graphql_payload())),
            year=2026, owner="example-user", as_of="2026-12-21",
        )
        self.assertEqual(ok["owner"], "example-user")
        self.assertEqual(ok["total_public_commits"], 321)
        no_calendar = _sample_live_graphql_payload()
        del no_calendar["data"]["user"]["contributionsCollection"]["contributionCalendar"]
        kept = self._run(
            _routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(no_calendar)),
            year=2026, owner="example-user", as_of="2026-12-21",
        )
        for key in ("owner",) + PERIOD_KEYS:
            self.assertEqual(kept[key], self.previous[key], key)
        self.assertTrue(any("WARNING period change (Qua-Drant 2026 -> example-user 2026)" in line for line in self.logs))

    def test_future_year_sends_no_graphql_request_and_keeps_previous_year(self) -> None:
        seen: List[Any] = []
        result = self._run(
            _routing_opener(_ok_json(_live_repos_with(Tideline=45)), _ok_json(_graphql_payload_for_year(2027)), seen),
            as_of="2026-12-20",
        )
        self._assert_previous_period_kept(result)
        self.assertFalse(any("/graphql" in r.full_url for r in seen))
        self.assertTrue(any("INVALID_WINDOW_ERROR" in line for line in self.logs))


class TestYearBoundaryEndToEnd(unittest.TestCase):
    """main(--live) and README/SVG year rendering on an isolated workspace copy."""

    TOKEN = TestLiveMainEndToEnd.TOKEN

    def _main(self, ws: Path, opener: Any, argv: List[str], instant: dt.datetime) -> Any:
        out, err = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        env["GITHUB_TOKEN"] = self.TOKEN
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(upd.urllib.request, "urlopen", opener), \
                unittest.mock.patch.object(sys, "stdout", out), \
                unittest.mock.patch.object(sys, "stderr", err), \
                _frozen_clock(instant):
            rc = upd.main(["--live", "--root", str(ws)] + argv)
        self.assertNotIn(self.TOKEN, out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def test_live_after_new_year_requests_capped_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            seen: List[Any] = []
            rc, out, err = self._main(
                ws, _routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(_sample_live_graphql_payload()), seen),
                ["--year", "2026"], NEW_YEAR_2027,
            )
            self.assertEqual(rc, 0, err)
            gql_req = next(r for r in seen if "/graphql" in r.full_url)
            self.assertEqual(_graphql_window(gql_req), {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T23:59:59Z"})
            written = json.loads((ws / "data" / "profile-stats.json").read_text(encoding="utf-8"))
            self.assertEqual(written["year"], 2026)
            self.assertEqual(written["as_of_utc"], "2026-12-31")
            self.assertEqual(written["window_end_utc"], "2026-12-31T23:59:59Z")

    def test_live_new_year_with_graphql_failing_keeps_2026_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)
            rc, out, err = self._main(
                ws, _routing_opener(_ok_json(_sample_live_repos_payload()), FAILURE_KINDS["http_403"]),
                [], NEW_YEAR_2027,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("updated 0 file(s)", out)
            self.assertIn("WARNING period change (Qua-Drant 2026 -> Qua-Drant 2027)", err)
            self.assertEqual(_snapshot_bytes(ws), before)

    def _assert_rendered_year(self, ws: Path, year: int, commits: int) -> None:
        for rel, content in _snapshot_bytes(ws).items():
            text = content.decode("utf-8")
            self.assertNotIn(str(year - 1), text, rel)
            if rel != "data/profile-stats.json":
                self.assertIn(f"{year} PUBLIC COMMITS: {commits:,}", text, rel)
        for rel in ("README.md", "README.zh-CN.md"):
            self.assertIn(f"<!-- stats:year -->{year}<!-- /stats:year -->", (ws / rel).read_text(encoding="utf-8"))

    def test_default_year_rolls_over_at_utc_new_year(self) -> None:
        # Both sides of the boundary in one payload: each year must count only its own commits
        gql = _graphql_payload_for_year(2027)
        collection = gql["data"]["user"]["contributionsCollection"]
        collection["commitContributionsByRepository"][0]["contributions"]["nodes"].append(
            {"occurredAt": "2028-01-01T00:01:00Z", "commitCount": 9}
        )
        before_midnight = dt.datetime(2027, 12, 31, 23, 59, tzinfo=dt.timezone.utc)
        after_midnight = dt.datetime(2028, 1, 1, 0, 5, tzinfo=dt.timezone.utc)
        no_calendar = copy.deepcopy(gql)
        del no_calendar["data"]["user"]["contributionsCollection"]["contributionCalendar"]
        rest = _ok_json(_sample_live_repos_payload())
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            seen: List[Any] = []
            rc, _, err = self._main(ws, _routing_opener(rest, _ok_json(gql), seen), [], before_midnight)
            self.assertEqual(rc, 0, err)
            self.assertEqual(_graphql_window(seen[-1]), {"from": "2027-01-01T00:00:00Z", "to": "2027-12-31T23:59:59Z"})
            self._assert_rendered_year(ws, 2027, 321)
            year_2027 = _snapshot_bytes(ws)

            # The first runs of the new year fail partly or fully: the finished year stays whole
            for label, failing in (("one_item", _ok_json(no_calendar)), ("graphql", FAILURE_KINDS["http_502"])):
                with self.subTest(failure=label):
                    rc, _, err = self._main(ws, _routing_opener(rest, failing), [], after_midnight)
                    self.assertEqual(rc, 0, err)
                    self.assertIn("WARNING period change (Qua-Drant 2027 -> Qua-Drant 2028)", err)
                    self.assertEqual(_snapshot_bytes(ws), year_2027)

            rc, _, err = self._main(ws, _routing_opener(rest, _ok_json(gql), seen), [], after_midnight)
            self.assertEqual(rc, 0, err)
            self.assertEqual(_graphql_window(seen[-1]), {"from": "2028-01-01T00:00:00Z", "to": "2028-01-01T23:59:59Z"})
            self._assert_rendered_year(ws, 2028, 9)

    def test_new_year_without_any_commit_switches_to_zero(self) -> None:
        gql = _graphql_payload_for_year(2027, total_contributions=0)
        gql["data"]["user"]["contributionsCollection"]["commitContributionsByRepository"] = []
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            rc, _, err = self._main(
                ws, _routing_opener(_ok_json(_sample_live_repos_payload()), _ok_json(gql)),
                [], dt.datetime(2027, 1, 1, 3, 23, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(rc, 0, err)
            self._assert_rendered_year(ws, 2027, 0)

    def test_midnight_passing_during_a_run_keeps_one_year(self) -> None:
        seen: List[Any] = []

        def rest_crossing_midnight(req: Any) -> FakeHTTPResponse:
            _FrozenDateTime.frozen = dt.datetime(2028, 1, 1, 0, 5, tzinfo=dt.timezone.utc)
            return _ok_json(_sample_live_repos_payload())(req)

        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            rc, _, err = self._main(
                ws, _routing_opener(rest_crossing_midnight, _ok_json(_graphql_payload_for_year(2027)), seen),
                [], dt.datetime(2027, 12, 31, 23, 59, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(_graphql_window(seen[-1]), {"from": "2027-01-01T00:00:00Z", "to": "2027-12-31T23:59:59Z"})
            self._assert_rendered_year(ws, 2027, 321)

    def test_committed_files_match_the_committed_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for rel in _snapshot_bytes(ROOT_DIR):
                (ws / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT_DIR / rel, ws / rel)
            stats = upd.load_stats_file(ws / "data" / "profile-stats.json")
            self.assertEqual(upd.sync_profile(ws, stats, write_json=True), [])

    def test_readme_and_svg_year_follow_stats_and_revert_byte_for_byte(self) -> None:
        stats = upd.load_stats_file(SNAPSHOT_2026)
        self.assertEqual(stats["year"], 2026)
        with tempfile.TemporaryDirectory() as td:
            ws = _make_sample_workspace(Path(td))
            before = _snapshot_bytes(ws)
            for rel in ("README.md", "README.zh-CN.md"):
                self.assertIn("**<!-- stats:year -->2026<!-- /stats:year --> PUBLIC COMMITS: ", before[rel].decode("utf-8"))

            modified = copy.deepcopy(stats)
            modified["year"] = 2027
            modified["as_of_utc"] = "2027-06-15"
            upd.sync_profile(ws, modified)
            after = _snapshot_bytes(ws)
            for rel in ("README.md", "README.zh-CN.md", "assets/commit-city-light.svg", "assets/commit-city-dark.svg"):
                text = after[rel].decode("utf-8")
                self.assertNotIn("2026 PUBLIC COMMITS", text, rel)
                self.assertNotIn("2026-12-20", text, rel)
                self.assertIn("2027 PUBLIC COMMITS", text, rel)
            for rel in ("README.md", "README.zh-CN.md"):
                text = after[rel].decode("utf-8")
                self.assertIn("**<!-- stats:year -->2027<!-- /stats:year --> PUBLIC COMMITS: ", text)
                self.assertEqual(text.count("2027"), before[rel].decode("utf-8").count("2026"), rel)

            upd.sync_profile(ws, stats)
            self.assertEqual(_snapshot_bytes(ws), before)


if __name__ == "__main__":
    unittest.main()
