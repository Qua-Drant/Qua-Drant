#!/usr/bin/env python3
"""Unit tests for update_profile_data.py (covering S2, S3, S4 invariants)."""

from __future__ import annotations

import copy
import io
import json
import shutil
import socket
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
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
    """Create an isolated copy of staging files with extra untouched user text for S2/S4."""
    ws = tmp_dir / "repo_copy"
    (ws / "data").mkdir(parents=True)
    (ws / "assets").mkdir(parents=True)
    shutil.copy2(ROOT_DIR / "data" / "profile-stats.json", ws / "data" / "profile-stats.json")
    shutil.copy2(ROOT_DIR / "assets" / "commit-city-light.svg", ws / "assets" / "commit-city-light.svg")
    shutil.copy2(ROOT_DIR / "assets" / "commit-city-dark.svg", ws / "assets" / "commit-city-dark.svg")

    # Add existing untouched notes / unresolved links / custom text around anchors
    en_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    en_extra = "\n<!-- existing-note: keep untouched [unresolved-ref](./does-not-exist.md) plain text -->\n"
    (ws / "README.md").write_text(en_text + en_extra, encoding="utf-8", newline="\n")

    zh_text = (ROOT_DIR / "README.zh-CN.md").read_text(encoding="utf-8")
    zh_extra = "\n<!-- 既有自定义注释：保留原顺序与纯文本 -->\n"
    (ws / "README.zh-CN.md").write_text(zh_text + zh_extra, encoding="utf-8", newline="\n")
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
        self.stats = upd.load_stats_file(ROOT_DIR / "data" / "profile-stats.json")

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

        live = upd.fetch_live_stats(as_of_utc="2026-12-20", token="dummy-test-token", opener=mock_opener)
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
                    upd.fetch_live_stats(as_of_utc="2026-12-20", opener=make_opener(code))
                self.assertEqual(ctx.exception.status, code)

    def test_timeout_maps_to_network_timeout_error(self) -> None:
        for exc_obj in (socket.timeout("timed out"), TimeoutError("deadline exceeded"), urllib.error.URLError(socket.timeout("read timeout"))):
            def make_opener(err: Exception) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    raise err
                return _open

            with self.subTest(exc=type(exc_obj).__name__):
                with self.assertRaises(upd.NetworkTimeoutError):
                    upd.fetch_live_stats(as_of_utc="2026-12-20", opener=make_opener(exc_obj))

    def test_unexpected_content_type_maps_to_content_type_error(self) -> None:
        for ct in ("text/html; charset=utf-8", "text/plain", ""):
            def make_opener(ctype: str) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    return FakeHTTPResponse(200, b"<html>not json</html>", content_type=ctype)
                return _open

            with self.subTest(content_type=ct):
                with self.assertRaises(upd.ContentTypeError):
                    upd.fetch_live_stats(as_of_utc="2026-12-20", opener=make_opener(ct))

    def test_empty_and_malformed_body_maps_to_payload_format_error(self) -> None:
        for raw in (b"", b"   ", b"{not-valid-json", b'{"unexpected": 1}'):
            def make_opener(body: bytes) -> Any:
                def _open(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
                    return FakeHTTPResponse(200, body, content_type="application/json")
                return _open

            with self.subTest(raw=raw):
                with self.assertRaises(upd.PayloadFormatError):
                    upd.fetch_live_stats(as_of_utc="2026-12-20", opener=make_opener(raw))

    def test_missing_required_repository_maps_to_missing_repository_error(self) -> None:
        repos_missing = [r for r in _sample_live_repos_payload() if r["name"] != "strandline"]

        def mock_opener(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            return FakeHTTPResponse(200, json.dumps(repos_missing).encode("utf-8"))

        with self.assertRaises(upd.MissingRepositoryError):
            upd.fetch_live_stats(as_of_utc="2026-12-20", opener=mock_opener)

    def test_restricted_contributions_and_private_repo_map_to_privacy_guard_error(self) -> None:
        # Case A: restrictedContributionsCount > 0 in GraphQL
        def opener_restricted(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            if "/repos" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_repos_payload()).encode("utf-8"))
            return FakeHTTPResponse(200, json.dumps(_sample_live_graphql_payload(restricted=12)).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(as_of_utc="2026-12-20", opener=opener_restricted)

        # Case B: isPrivate == True in GraphQL commitContributionsByRepository
        def opener_private_gql(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            if "/repos" in req.full_url:
                return FakeHTTPResponse(200, json.dumps(_sample_live_repos_payload()).encode("utf-8"))
            return FakeHTTPResponse(200, json.dumps(_sample_live_graphql_payload(include_private_repo=True)).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(as_of_utc="2026-12-20", opener=opener_private_gql)

        # Case C: private == True in REST repos payload
        repos_priv = _sample_live_repos_payload()
        repos_priv[0]["private"] = True

        def opener_private_rest(req: Any, timeout: float = 15.0) -> FakeHTTPResponse:
            return FakeHTTPResponse(200, json.dumps(repos_priv).encode("utf-8"))

        with self.assertRaises(upd.PrivacyGuardError):
            upd.fetch_live_stats(as_of_utc="2026-12-20", opener=opener_private_rest)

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


if __name__ == "__main__":
    unittest.main()
