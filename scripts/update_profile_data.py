#!/usr/bin/env python3
"""Deterministic profile data & Commit City SVG updater (Python 3 stdlib only).

Usage:
  Offline deterministic regeneration from snapshot JSON:
    python scripts/update_profile_data.py --input data/profile-stats.json

  Live public-data refresh (public repos + public GraphQL commit contributions):
    python scripts/update_profile_data.py --live

  --live reads an optional token from GITHUB_TOKEN or GH_TOKEN. Any item that cannot be
  fetched (stars per repository, public contributions total, public commit months) keeps
  its previous value from data/profile-stats.json and is reported as a WARNING on stderr.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import socket
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


MONTH_ORDER: Tuple[str, ...] = (
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
    "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
)

MONTH_X: Tuple[int, ...] = (22, 47, 72, 97, 122, 147, 172, 197, 222, 247, 272, 297)

REQUIRED_REPOS: Tuple[Dict[str, Any], ...] = (
    {"name": "GAMOF", "display_name": "GAMOF", "url": "https://github.com/Qua-Drant/GAMOF", "language": "Python", "fallback_tag": None},
    {"name": "Tideline", "display_name": "Tideline", "url": "https://github.com/Qua-Drant/Tideline", "language": "TypeScript", "fallback_tag": None},
    {"name": "VoxAero", "display_name": "VoxAero", "url": "https://github.com/Qua-Drant/VoxAero", "language": "Python", "fallback_tag": None},
    {"name": "2025_LiDAR_PCTools", "display_name": "2025_LiDAR_PCTools", "url": "https://github.com/Qua-Drant/2025_LiDAR_PCTools", "language": "C++", "fallback_tag": None},
    {"name": "P2Txt", "display_name": "P2Txt", "url": "https://github.com/Qua-Drant/P2Txt", "language": "Python", "fallback_tag": "3D"},
    {"name": "gpool", "display_name": "gpool", "url": "https://github.com/Qua-Drant/gpool", "language": "Python", "fallback_tag": None},
    {"name": "strandline", "display_name": "Strandline", "url": "https://github.com/Qua-Drant/strandline", "language": "Rust", "fallback_tag": None},
    {"name": "Tuneprint", "display_name": "Tuneprint", "url": "https://github.com/Qua-Drant/Tuneprint", "language": "Vue", "fallback_tag": "AI"},
)

LANG_NORMALIZE: Dict[str, str] = {
    "typescript": "TS",
    "ts": "TS",
    "python": "PY",
    "py": "PY",
    "rust": "RUST",
    "c++": "C++",
    "cpp": "C++",
    "vue": "VUE",
    "matlab": "MATLAB",
}

ARCH_BY_MONTH: Dict[str, str] = {
    "JAN": "stone",
    "FEB": "gable",
    "MAR": "stepped",
    "APR": "mansard",
    "MAY": "guildhall",
    "JUN": "turret",
    "JUL": "warehouse",
    "AUG": "stepped",
    "SEP": "mansard",
    "OCT": "gable",
    "NOV": "mansard",
    "DEC": "stone",
}


# ---------------------------------------------------------------------------
# Typed error hierarchy (deterministic failure classification)
# ---------------------------------------------------------------------------

class ProfileUpdateError(Exception):
    """Base error for profile update failures."""
    code = "PROFILE_UPDATE_ERROR"


class HttpStatusError(ProfileUpdateError):
    """Raised when an upstream HTTP response returns a non-200 status."""
    code = "HTTP_STATUS_ERROR"

    def __init__(self, status: int, url: str, detail: str = "") -> None:
        self.status = status
        self.url = url
        msg = f"HTTP {status} from {url}"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


class NetworkTimeoutError(ProfileUpdateError):
    """Raised when an upstream network request times out."""
    code = "NETWORK_TIMEOUT_ERROR"


class ContentTypeError(ProfileUpdateError):
    """Raised when an upstream response has an unexpected Content-Type."""
    code = "CONTENT_TYPE_ERROR"


class PayloadFormatError(ProfileUpdateError):
    """Raised when response body or snapshot JSON is empty, malformed, or inconsistent."""
    code = "PAYLOAD_FORMAT_ERROR"


class MissingRepositoryError(ProfileUpdateError):
    """Raised when any of the 8 required public repositories is missing."""
    code = "MISSING_REPOSITORY_ERROR"


class PrivacyGuardError(ProfileUpdateError):
    """Raised when private repositories or restricted contributions are detected."""
    code = "PRIVACY_GUARD_ERROR"


class AtomicWriteError(ProfileUpdateError):
    """Raised when atomic file replacement fails after rollback."""
    code = "ATOMIC_WRITE_ERROR"


class InvalidWindowError(ProfileUpdateError):
    """Raised when the requested year has not started yet, so no query window exists."""
    code = "INVALID_WINDOW_ERROR"


# ---------------------------------------------------------------------------
# Validation & normalization
# ---------------------------------------------------------------------------

def normalize_lang_code(lang: Optional[str]) -> Optional[str]:
    if lang is None:
        return None
    cleaned = str(lang).strip()
    if not cleaned:
        return None
    return LANG_NORMALIZE.get(cleaned.lower(), cleaned.upper())


def validate_stats(data: Any) -> Dict[str, Any]:
    """Validate profile stats dictionary strictly before rendering or writing."""
    if not isinstance(data, dict):
        raise PayloadFormatError("Stats payload must be a JSON object.")

    owner = data.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        raise PayloadFormatError("Missing or invalid 'owner'.")

    year = data.get("year")
    if not isinstance(year, int) or isinstance(year, bool) or year < 2008 or year > 2100:
        raise PayloadFormatError("Missing or invalid 'year'.")

    as_of_utc = data.get("as_of_utc")
    if not isinstance(as_of_utc, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of_utc):
        raise PayloadFormatError("Missing or invalid 'as_of_utc' (expected YYYY-MM-DD).")

    metric = data.get("metric")
    if metric != "public_commits":
        raise PayloadFormatError(f"Unsupported metric '{metric}'; expected 'public_commits'.")

    restricted = data.get("restricted_contributions_count", 0)
    if not isinstance(restricted, int) or isinstance(restricted, bool) or restricted < 0:
        raise PayloadFormatError("Invalid 'restricted_contributions_count'.")
    if restricted > 0:
        raise PrivacyGuardError(
            f"Refusing stats with restricted_contributions_count={restricted} (> 0)."
        )

    months = data.get("months")
    if not isinstance(months, list) or len(months) != 12:
        raise PayloadFormatError("Field 'months' must be a list of exactly 12 entries.")

    seen_months: List[str] = []
    computed_total = 0
    max_commits = 0
    peak_month: Optional[str] = None

    for idx, entry in enumerate(months):
        if not isinstance(entry, dict):
            raise PayloadFormatError(f"Month entry at index {idx} must be an object.")
        m_name = entry.get("month")
        if m_name != MONTH_ORDER[idx]:
            raise PayloadFormatError(
                f"Expected month '{MONTH_ORDER[idx]}' at index {idx}, got '{m_name}'."
            )
        commits = entry.get("commits")
        if not isinstance(commits, int) or isinstance(commits, bool) or commits < 0:
            raise PayloadFormatError(f"Invalid commit count for {m_name}: {commits!r}.")
        seen_months.append(m_name)
        computed_total += commits
        if commits > max_commits:
            max_commits = commits
            peak_month = m_name

    declared_total = data.get("total_public_commits")
    if not isinstance(declared_total, int) or isinstance(declared_total, bool):
        raise PayloadFormatError("Missing or invalid 'total_public_commits'.")
    if declared_total != computed_total:
        raise PayloadFormatError(
            f"total_public_commits ({declared_total}) != sum(months) ({computed_total})."
        )

    total_contribs = data.get("total_public_contributions")
    if not isinstance(total_contribs, int) or isinstance(total_contribs, bool) or total_contribs < 0:
        raise PayloadFormatError("Missing or invalid 'total_public_contributions'.")
    if total_contribs < declared_total:
        raise PayloadFormatError(
            f"total_public_contributions ({total_contribs}) < total_public_commits ({declared_total})."
        )

    declared_peak = data.get("peak_month")
    if max_commits == 0:
        if declared_peak is not None:
            raise PayloadFormatError("peak_month must be null when total_public_commits == 0.")
    else:
        if declared_peak != peak_month:
            raise PayloadFormatError(
                f"peak_month ({declared_peak!r}) does not match computed peak ({peak_month!r})."
            )

    repos = data.get("repositories")
    if not isinstance(repos, list):
        raise PayloadFormatError("Field 'repositories' must be a list.")

    repo_by_name: Dict[str, Dict[str, Any]] = {}
    for repo in repos:
        if not isinstance(repo, dict):
            raise PayloadFormatError("Each repository entry must be an object.")
        if repo.get("is_private") is True or repo.get("private") is True:
            raise PrivacyGuardError(
                f"Private repository '{repo.get('name')}' is not permitted in public profile data."
            )
        r_name = repo.get("name")
        if not isinstance(r_name, str) or not r_name:
            raise PayloadFormatError("Repository entry missing 'name'.")
        stars = repo.get("stars")
        if not isinstance(stars, int) or isinstance(stars, bool) or stars < 0:
            raise PayloadFormatError(f"Invalid star count for repository '{r_name}': {stars!r}.")
        repo_by_name[r_name] = repo

    missing = [spec["name"] for spec in REQUIRED_REPOS if spec["name"] not in repo_by_name]
    if missing:
        raise MissingRepositoryError(
            f"Missing required public repositories: {', '.join(missing)}."
        )

    # Enforce lowercase canonical URL for strandline
    strandline_url = repo_by_name["strandline"].get("url", "")
    if strandline_url != "https://github.com/Qua-Drant/strandline":
        raise PayloadFormatError(
            f"Repository 'strandline' must use lowercase URL 'https://github.com/Qua-Drant/strandline', got {strandline_url!r}."
        )

    return data


# ---------------------------------------------------------------------------
# Live GitHub public data fetching (stdlib urllib)
# ---------------------------------------------------------------------------

GRAPHQL_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
      }
      commitContributionsByRepository(maxRepositories: 100) {
        repository {
          name
          isPrivate
          primaryLanguage {
            name
          }
        }
        contributions(first: 100) {
          nodes {
            occurredAt
            commitCount
          }
        }
      }
    }
  }
}
""".strip()


def _http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 15.0,
    opener: Optional[Callable[..., Any]] = None,
) -> Any:
    req_headers = {
        "Accept": "application/json",
        "User-Agent": "Qua-Drant-Profile-Updater/1.0",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    open_fn = opener or urllib.request.urlopen

    try:
        resp = open_fn(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise HttpStatusError(exc.code, url, str(exc.reason)) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise NetworkTimeoutError(f"Request timed out for {url}: {exc}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)) or "timed out" in str(exc.reason).lower():
            raise NetworkTimeoutError(f"Request timed out for {url}: {exc.reason}") from exc
        raise HttpStatusError(0, url, str(exc.reason)) from exc

    with resp:
        status = getattr(resp, "status", None)
        if status is None and hasattr(resp, "getcode"):
            status = resp.getcode()
        if status != 200:
            raise HttpStatusError(int(status or 0), url, "Unexpected HTTP status")

        content_type = ""
        if hasattr(resp, "headers") and resp.headers is not None:
            content_type = str(resp.headers.get("Content-Type", ""))
        if "application/json" not in content_type.lower():
            raise ContentTypeError(
                f"Expected application/json from {url}, got Content-Type={content_type!r}"
            )

        raw = resp.read()
        if not raw or not raw.strip():
            raise PayloadFormatError(f"Empty response body from {url}.")

        try:
            text = raw.decode("utf-8")
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PayloadFormatError(f"Malformed JSON from {url}: {exc}") from exc


def _auth_headers(token: Optional[str]) -> Dict[str, str]:
    auth_token = token if token is not None else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    headers: Dict[str, str] = {}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    return headers


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _year_or_current(year: Optional[int]) -> int:
    """Return ``year``, or the current UTC year when it is None."""
    return _utc_now().year if year is None else year


def _live_window(
    year: int,
    as_of_utc: Optional[str],
    now_utc: Optional[dt.datetime] = None,
) -> Tuple[str, str, str]:
    """Return ``(as_of_utc, window_start_utc, window_end_utc)`` for one calendar year.

    The end date is ``as_of_utc`` (or today in UTC, from ``now_utc`` when given) capped at
    ``<year>-12-31``, so the window never reaches into the next year. An end date before
    ``<year>-01-01`` raises InvalidWindowError instead of building an inverted window.
    """
    today_utc = as_of_utc or (now_utc or _utc_now()).strftime("%Y-%m-%d")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", today_utc):
        if today_utc < f"{year}-01-01":
            raise InvalidWindowError(f"Year {year} has not started as of {today_utc} UTC.")
        today_utc = min(today_utc, f"{year}-12-31")
    return today_utc, f"{year}-01-01T00:00:00Z", f"{today_utc}T23:59:59Z"


def _fetch_repo_lookup(
    owner: str,
    headers: Dict[str, str],
    timeout: float,
    opener: Optional[Callable[..., Any]],
) -> Dict[str, Dict[str, Any]]:
    repos_url = f"https://api.github.com/users/{owner}/repos?per_page=100"
    repos_payload = _http_json_request(
        repos_url,
        headers=headers,
        timeout=timeout,
        opener=opener,
    )
    if not isinstance(repos_payload, list):
        raise PayloadFormatError("GitHub repos API must return a JSON list.")

    repo_lookup: Dict[str, Dict[str, Any]] = {}
    for item in repos_payload:
        if not isinstance(item, dict):
            raise PayloadFormatError("Each repo entry from GitHub API must be an object.")
        if item.get("private") is True:
            raise PrivacyGuardError(
                f"GitHub repos API returned private repository '{item.get('name')}'."
            )
        r_name = item.get("name")
        if isinstance(r_name, str) and r_name:
            repo_lookup[r_name] = item
    return repo_lookup


def _repository_entry(spec: Dict[str, Any], found: Dict[str, Any]) -> Dict[str, Any]:
    stars = found.get("stargazers_count")
    if not isinstance(stars, int) or isinstance(stars, bool) or stars < 0:
        raise PayloadFormatError(f"Invalid stargazers_count for {spec['name']}: {stars!r}")
    return {
        "name": spec["name"],
        "display_name": spec["display_name"],
        "url": spec["url"],
        "language": found.get("language") or spec["language"],
        "stars": stars,
        "fallback_tag": spec["fallback_tag"],
        "is_private": False,
    }


def _build_repositories(repo_lookup: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    repositories: List[Dict[str, Any]] = []
    missing_names: List[str] = []
    for spec in REQUIRED_REPOS:
        found = repo_lookup.get(spec["name"])
        if found is None:
            missing_names.append(spec["name"])
            continue
        repositories.append(_repository_entry(spec, found))
    if missing_names:
        raise MissingRepositoryError(
            f"Missing required public repositories from GitHub API: {', '.join(missing_names)}."
        )
    return repositories


def _fetch_contributions_collection(
    owner: str,
    window_start: str,
    window_end: str,
    headers: Dict[str, str],
    timeout: float,
    opener: Optional[Callable[..., Any]],
) -> Dict[str, Any]:
    gql_headers = dict(headers)
    gql_headers["Content-Type"] = "application/json"
    gql_body = json.dumps({
        "query": GRAPHQL_QUERY,
        "variables": {"login": owner, "from": window_start, "to": window_end},
    }).encode("utf-8")

    gql_payload = _http_json_request(
        "https://api.github.com/graphql",
        method="POST",
        headers=gql_headers,
        body=gql_body,
        timeout=timeout,
        opener=opener,
    )
    if not isinstance(gql_payload, dict):
        raise PayloadFormatError("GitHub GraphQL response must be a JSON object.")
    if gql_payload.get("errors"):
        raise PayloadFormatError(f"GitHub GraphQL returned errors: {gql_payload['errors']}")

    user_obj = (gql_payload.get("data") or {}).get("user")
    if not isinstance(user_obj, dict):
        raise PayloadFormatError("Missing 'data.user' in GraphQL response.")
    cc = user_obj.get("contributionsCollection")
    if not isinstance(cc, dict):
        raise PayloadFormatError("Missing 'contributionsCollection' in GraphQL response.")

    restricted = cc.get("restrictedContributionsCount", 0)
    if not isinstance(restricted, int) or isinstance(restricted, bool) or restricted < 0:
        raise PayloadFormatError(f"Invalid restrictedContributionsCount: {restricted!r}")
    if restricted > 0:
        raise PrivacyGuardError(
            f"Refusing live GraphQL data with restrictedContributionsCount={restricted} (> 0)."
        )
    return cc


def _parse_total_contributions(cc: Dict[str, Any]) -> int:
    cal = cc.get("contributionCalendar")
    if not isinstance(cal, dict):
        raise PayloadFormatError("Missing 'contributionCalendar' in GraphQL response.")
    total_contribs = cal.get("totalContributions")
    if not isinstance(total_contribs, int) or isinstance(total_contribs, bool) or total_contribs < 0:
        raise PayloadFormatError(f"Invalid contributionCalendar.totalContributions: {total_contribs!r}")
    return total_contribs


def _parse_commit_months(cc: Dict[str, Any], year: int) -> Tuple[List[Dict[str, Any]], Optional[str], int]:
    by_repo = cc.get("commitContributionsByRepository")
    if not isinstance(by_repo, list):
        raise PayloadFormatError("Missing 'commitContributionsByRepository' list in GraphQL response.")

    month_totals = [0] * 12
    month_langs: List[Dict[str, int]] = [{} for _ in range(12)]

    for entry in by_repo:
        if not isinstance(entry, dict):
            raise PayloadFormatError("Invalid commitContributionsByRepository item.")
        repo_meta = entry.get("repository") or {}
        if repo_meta.get("isPrivate") is True:
            raise PrivacyGuardError(
                f"Private repository '{repo_meta.get('name')}' detected in GraphQL commit contributions."
            )
        raw_lang = ((repo_meta.get("primaryLanguage") or {}).get("name")) or "OTHER"
        lang_code = normalize_lang_code(raw_lang) or "OTHER"

        nodes = (entry.get("contributions") or {}).get("nodes")
        if not isinstance(nodes, list):
            raise PayloadFormatError("Missing contributions.nodes list in GraphQL response.")
        for node in nodes:
            if not isinstance(node, dict):
                raise PayloadFormatError("Invalid contribution node.")
            occurred = node.get("occurredAt")
            count = node.get("commitCount")
            if not isinstance(occurred, str) or len(occurred) < 7:
                raise PayloadFormatError(f"Invalid occurredAt timestamp: {occurred!r}")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise PayloadFormatError(f"Invalid commitCount: {count!r}")
            try:
                node_year = int(occurred[0:4])
                node_month = int(occurred[5:7])
            except ValueError as exc:
                raise PayloadFormatError(f"Unparseable occurredAt: {occurred!r}") from exc
            if node_year != year or not (1 <= node_month <= 12):
                continue
            m_idx = node_month - 1
            month_totals[m_idx] += count
            month_langs[m_idx][lang_code] = month_langs[m_idx].get(lang_code, 0) + count

    months_out: List[Dict[str, Any]] = []
    peak_month: Optional[str] = None
    max_commits = 0
    for idx, m_name in enumerate(MONTH_ORDER):
        c_val = month_totals[idx]
        langs_dict = dict(sorted(month_langs[idx].items(), key=lambda kv: (-kv[1], kv[0])))
        dom_lang = next(iter(langs_dict.keys()), None) if c_val > 0 else None
        if c_val > max_commits:
            max_commits = c_val
            peak_month = m_name
        months_out.append({
            "month": m_name,
            "commits": c_val,
            "dominant_lang": dom_lang,
            "languages": langs_dict,
        })
    return months_out, peak_month, sum(month_totals)


def fetch_live_stats(
    *,
    owner: str = "Qua-Drant",
    year: Optional[int] = None,
    as_of_utc: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 15.0,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Fetch public repositories and public commit contributions from GitHub APIs.

    ``year`` defaults to the current UTC year.
    """
    year = _year_or_current(year)
    today_utc, window_start, window_end = _live_window(year, as_of_utc)
    common_headers = _auth_headers(token)

    repositories = _build_repositories(_fetch_repo_lookup(owner, common_headers, timeout, opener))
    cc = _fetch_contributions_collection(owner, window_start, window_end, common_headers, timeout, opener)
    total_contribs = _parse_total_contributions(cc)
    months_out, peak_month, total_commits = _parse_commit_months(cc, year)

    result = {
        "owner": owner,
        "year": year,
        "window_start_utc": window_start,
        "window_end_utc": window_end,
        "as_of_utc": today_utc,
        "metric": "public_commits",
        "source": "GitHub GraphQL contributionsCollection.commitContributionsByRepository (isPrivate == false, restrictedContributionsCount == 0)",
        "restricted_contributions_count": 0,
        "total_public_commits": total_commits,
        "total_public_contributions": total_contribs,
        "peak_month": peak_month,
        "months": months_out,
        "repositories": repositories,
    }
    return validate_stats(result)


def _warn(log: Callable[[str], None], item: str, exc: ProfileUpdateError) -> None:
    log(f"WARNING [{exc.code}] {item}: kept previous value(s); {exc}")


def _warn_period_kept(log: Callable[[str], None], previous: Dict[str, Any], owner: str, year: int) -> None:
    log(
        f"WARNING period change ({previous['owner']} {previous['year']} -> {owner} {year}): "
        f"kept the whole previous {previous['year']} snapshot (year, window, commits, contributions); "
        f"refusing to mix it with partial {year} data"
    )


def _apply_new_period(
    merged: Dict[str, Any],
    previous: Dict[str, Any],
    cc: Dict[str, Any],
    *,
    owner: str,
    year: int,
    window: Tuple[str, str, str],
    emit: Callable[[str], None],
) -> Dict[str, Any]:
    """Switch to a new owner/year only when every GraphQL item is valid; otherwise keep ``merged`` as is."""
    today_utc, window_start, window_end = window
    candidate = json.loads(json.dumps(merged))
    try:
        months_out, peak_month, total_commits = _parse_commit_months(cc, year)
        candidate.update({
            "owner": owner,
            "year": year,
            "window_start_utc": window_start,
            "window_end_utc": window_end,
            "as_of_utc": today_utc,
            "total_public_commits": total_commits,
            "total_public_contributions": _parse_total_contributions(cc),
            "peak_month": peak_month,
            "months": months_out,
        })
        result = validate_stats(candidate)
    except ProfileUpdateError as exc:
        _warn(emit, "contributions and commits", exc)
        _warn_period_kept(emit, previous, owner, year)
        return validate_stats(merged)
    emit(f"INFO commits: refreshed monthly public commits for {owner} {year}")
    emit(f"INFO contributions: refreshed total_public_contributions for {owner} {year}")
    return result


def fetch_live_stats_with_fallback(
    previous: Dict[str, Any],
    *,
    owner: str = "Qua-Drant",
    year: Optional[int] = None,
    as_of_utc: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 15.0,
    opener: Optional[Callable[..., Any]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Like fetch_live_stats, but keep the previous snapshot value for every item that cannot be fetched.

    Items are refreshed independently: per-repository stars (REST), public contributions total and
    public commit months (GraphQL). A failed item keeps its value from ``previous`` and is reported
    through ``log``; successfully fetched items are still applied. ``year`` defaults to the current
    UTC year.

    When ``year`` or ``owner`` differs from ``previous``, the GraphQL items switch together: the new
    period is applied only if both commits and contributions are fetched; otherwise year, window,
    commits and contributions all stay at the previous snapshot. Stars are refreshed either way.
    """
    emit = log or (lambda msg: print(msg, file=sys.stderr))
    year = _year_or_current(year)
    validate_stats(previous)
    merged = json.loads(json.dumps(previous))
    common_headers = _auth_headers(token)
    period_changed = year != previous["year"] or owner != previous["owner"]

    try:
        repo_lookup = _fetch_repo_lookup(owner, common_headers, timeout, opener)
    except ProfileUpdateError as exc:
        _warn(emit, "stars (all repositories)", exc)
    else:
        previous_repos = {r["name"]: r for r in previous["repositories"]}
        repositories: List[Dict[str, Any]] = []
        refreshed = 0
        for spec in REQUIRED_REPOS:
            found = repo_lookup.get(spec["name"])
            try:
                if found is None:
                    raise MissingRepositoryError(f"Repository '{spec['name']}' not returned by GitHub API.")
                repositories.append(_repository_entry(spec, found))
                refreshed += 1
            except ProfileUpdateError as exc:
                _warn(emit, f"stars ({spec['name']})", exc)
                repositories.append(dict(previous_repos[spec["name"]]))
        merged["repositories"] = repositories
        emit(f"INFO stars: refreshed {refreshed}/{len(REQUIRED_REPOS)} repositories")

    try:
        today_utc, window_start, window_end = _live_window(year, as_of_utc)
        cc = _fetch_contributions_collection(owner, window_start, window_end, common_headers, timeout, opener)
    except ProfileUpdateError as exc:
        _warn(emit, "contributions and commits", exc)
        if period_changed:
            _warn_period_kept(emit, previous, owner, year)
        return validate_stats(merged)

    if period_changed:
        return _apply_new_period(
            merged, previous, cc,
            owner=owner, year=year, window=(today_utc, window_start, window_end), emit=emit,
        )

    candidate = json.loads(json.dumps(merged))
    try:
        months_out, peak_month, total_commits = _parse_commit_months(cc, year)
    except PrivacyGuardError as exc:
        # Private data in the collection taints its calendar total as well
        _warn(emit, "contributions and commits", exc)
        return validate_stats(merged)
    except ProfileUpdateError as exc:
        _warn(emit, "commits", exc)
    else:
        candidate.update({
            "window_start_utc": window_start,
            "window_end_utc": window_end,
            "as_of_utc": today_utc,
            "total_public_commits": total_commits,
            "peak_month": peak_month,
            "months": months_out,
        })
        emit("INFO commits: refreshed monthly public commits")
    try:
        candidate["total_public_contributions"] = _parse_total_contributions(cc)
        emit("INFO contributions: refreshed total_public_contributions")
    except ProfileUpdateError as exc:
        _warn(emit, "contributions", exc)
    try:
        merged = validate_stats(candidate)
    except ProfileUpdateError as exc:
        _warn(emit, "contributions and commits", exc)
    return validate_stats(merged)


# ---------------------------------------------------------------------------
# Commit City SVG Renderer (waterfront architecture + zero-height quay fix)
# ---------------------------------------------------------------------------

COMMIT_PALETTES: Dict[str, Dict[str, str]] = {
    "dark": {
        "bg": "#0d1117",
        "water": "#112233",
        "waterHi": "#244866",
        "waterDeep": "#0d1927",
        "gold": "#f4b860",
        "cyan": "#56cfe1",
        "mint": "#6be5cf",
        "rose": "#e07a8e",
        "hudBg": "#101621",
        "hudBorder": "#324359",
        "hudText": "#f2f7fc",
        "hudMuted": "#a2b2c6",
        "cnRoof": "#2b3e52",
        "cnRoofHi": "#5a7891",
        "cnSnow": "#e2eef8",
        "cnPillar": "#99483d",
        "cnBridge": "#526170",
        "cnBridgeHi": "#7c8fa1",
        "lantern": "#f4b860",
        "lanternCore": "#fff1c4",
        "wood": "#573c2e",
        "boat": "#4d3528",
        "farHill": "#111b29",
        "midHill": "#172536",
        "zeroTick": "#3a4c61",
        "zeroText": "#708296",
        "dockBg": "#0e1520",
        "dockLine": "#26364a",
        "peakCol": "#ffffff",
        "promenade": "#141e2b",
        "quayJoint": "#1a2636",
    },
    "light": {
        "bg": "#ffffff",
        "water": "#aac8d2",
        "waterHi": "#d8edf2",
        "waterDeep": "#8eb1bd",
        "gold": "#b8732a",
        "cyan": "#1f6f8b",
        "mint": "#1f7f73",
        "rose": "#b84a39",
        "hudBg": "#faf6ee",
        "hudBorder": "#c4b69e",
        "hudText": "#1a222b",
        "hudMuted": "#53606e",
        "cnRoof": "#4f6576",
        "cnRoofHi": "#8aa0b0",
        "cnSnow": "#ffffff",
        "cnPillar": "#b84a39",
        "cnBridge": "#c2b8a6",
        "cnBridgeHi": "#e6ded0",
        "lantern": "#c97a26",
        "lanternCore": "#fff3c4",
        "wood": "#9e7a58",
        "boat": "#8c6647",
        "farHill": "#d5ddd8",
        "midHill": "#c5d1cf",
        "zeroTick": "#b5aa96",
        "zeroText": "#7d8792",
        "dockBg": "#f5efe4",
        "dockLine": "#cfc4b0",
        "peakCol": "#111827",
        "promenade": "#dcd4c4",
        "quayJoint": "#96a2ae",
    },
}


def _rect(x: float, y: float, w: float, h: float, fill: str, extra: str = "") -> str:
    return f'<rect x="{int(round(x))}" y="{int(round(y))}" width="{int(round(w))}" height="{int(round(h))}" fill="{fill}"{extra}/>'


def _dither_glow(cx: int, cy: int, rad: int, col: str, max_op: float = 0.42) -> str:
    d1: List[str] = []
    d2: List[str] = []
    d3: List[str] = []
    step = 2 if rad > 24 else 1
    for dy in range(-rad, rad + 1, step):
        for dx in range(-rad, rad + 1, step):
            dist = math.hypot(dx, dy) / rad
            if dist > 1.0:
                continue
            x = cx + dx
            y = cy + dy
            checker = (((x + y) // step) & 1) == 0
            seg = f"M{x} {y}h{step}v{step}h-{step}z"
            if dist < 0.36:
                d1.append(seg)
            elif dist < 0.72 and checker:
                d2.append(seg)
            elif dist < 0.96 and checker and (((x // step) & 1) == 0):
                d3.append(seg)
    out = ""
    if d1:
        out += f'<path d="{"".join(d1)}" fill="{col}" opacity="{max_op:.2f}"/>'
    if d2:
        out += f'<path d="{"".join(d2)}" fill="{col}" opacity="{max_op * 0.6:.2f}"/>'
    if d3:
        out += f'<path d="{"".join(d3)}" fill="{col}" opacity="{max_op * 0.3:.2f}"/>'
    return out


def _draw_lantern_figure(x: int, y: int, scale: float, mode: str) -> str:
    is_dark = mode == "dark"
    hair = "#1c222d" if is_dark else "#24272e"
    hair_hi = "#3f4c61" if is_dark else "#4e5563"
    skin = "#f7efe3"
    outline = "#181c24"
    hoodie = "#dce4ee" if is_dark else "#e8e2d6"
    hoodie_shade = "#98a6b8" if is_dark else "#b8b0a2"
    glow = "#f4b860" if is_dark else "#c97a26"
    rim = "#8ea4bc"
    lens = "#e6f6fc"
    parts = [
        f'<g transform="translate({x},{y}) scale({scale:.2f})">',
        _rect(1, 0, 8, 1, hair_hi), _rect(0, 1, 10, 1, hair_hi),
        _rect(1, 1, 8, 2, hair), _rect(0, 2, 10, 2, hair),
        _rect(1, 4, 8, 4, skin), _rect(1, 4, 2, 1, hair), _rect(5, 4, 2, 1, hair),
        _rect(1, 5, 3, 2, rim), _rect(5, 5, 3, 2, rim), _rect(4, 5, 1, 1, rim),
        _rect(2, 5, 1, 1, lens), _rect(6, 5, 1, 1, lens),
        _rect(2, 6, 1, 1, outline), _rect(6, 6, 1, 1, outline), _rect(4, 7, 2, 1, outline),
        _rect(1, 8, 8, 5, hoodie), _rect(0, 9, 1, 4, hoodie_shade), _rect(9, 9, 1, 4, hoodie_shade),
        _rect(2, 13, 2, 2, outline), _rect(6, 13, 2, 2, outline),
        _rect(10, 9, 2, 1, hoodie_shade),
        f'<rect x="11" y="10" width="2" height="3" fill="{glow}" class="a-win-a"/>',
        f'<rect x="10" y="9" width="4" height="5" fill="{glow}" opacity="0.26"/>',
        "</g>",
    ]
    return "".join(parts)


def _lang_color(lang_code: Optional[str], p: Dict[str, str]) -> str:
    norm = normalize_lang_code(lang_code)
    if norm == "TS":
        return p["lantern"]
    if norm == "PY":
        return p["cyan"]
    if norm == "RUST":
        return p["mint"]
    if norm == "C++":
        return p["rose"]
    return p["zeroTick"]


def _build_artisan_tower(
    bx: int,
    base_y: int,
    w: int,
    target_h: int,
    lang_col: str,
    arch: str,
    seed: int,
    p: Dict[str, str],
    is_dark: bool,
) -> Tuple[str, int]:
    """Render one waterfront tower strictly within [base_y - target_h, base_y]."""
    s: List[str] = []
    x0 = int(round(bx - w / 2))
    top_y = base_y - target_h

    wall_mid = ("#243447" if arch in ("stone", "warehouse") else "#2d3b4e") if is_dark else "#cbc2b2"
    wall_lit = ("#334861" if arch in ("stone", "warehouse") else "#3d4f66") if is_dark else "#dfd7c8"
    wall_sh = "#182230" if is_dark else "#a89f8f"
    trim_dark = "#111824" if is_dark else "#6c7a88"
    if arch in ("campanile", "guildhall"):
        roof_main, roof_lit = "#9e3e38", "#c9574d"
    elif arch in ("mansard", "turret"):
        roof_main, roof_lit = "#293e59", "#446287"
    else:
        roof_main, roof_lit = "#8f3b35", "#b84b42"

    base_roof_h = {
        "campanile": 12,
        "guildhall": 10,
        "turret": 9,
        "stepped": 7,
    }.get(arch, 6)

    # Strictly clamp roof height so wall_top never exceeds base_y (zero spillover into canal)
    roof_h = min(base_roof_h, max(1, target_h - 2)) if target_h > 2 else 0
    wall_top = top_y + roof_h
    wall_h = max(0, base_y - wall_top)

    if wall_h > 0:
        sh_w = max(2, int(round(w * 0.28)))
        s.append(_rect(x0, wall_top, w, wall_h, wall_mid))
        s.append(_rect(x0, wall_top, sh_w, wall_h, wall_sh))
        s.append(_rect(x0 + w - 2, wall_top, 2, wall_h, wall_lit))
        s.append(_rect(x0, wall_top, w, 1, trim_dark))
        plinth_h = min(2, wall_h)
        s.append(_rect(x0, base_y - plinth_h, w, plinth_h, trim_dark))

        if arch == "warehouse" and wall_h >= 7:
            n_arch = max(2, w // 7)
            a_gap = max(4, (w - 2) // n_arch)
            for ai in range(n_arch):
                ax = x0 + 2 + ai * a_gap
                s.append(_rect(ax, base_y - 6, 4, 5, trim_dark))
                s.append(_rect(ax + 1, base_y - 5, 2, 4, lang_col, ' opacity="0.72"'))
        elif arch in ("guildhall", "campanile") and wall_h >= 6:
            s.append(_rect(x0 + 2, wall_top + 2, 1, wall_h - 4, trim_dark))
            s.append(_rect(x0 + w - 3, wall_top + 2, 1, wall_h - 4, trim_dark))
            s.append(_rect(x0 - 1, wall_top, w + 2, 2, lang_col, ' opacity="0.88"'))
            if wall_h > 26:
                mid_y = wall_top + int(round(wall_h * 0.48))
                s.append(_rect(x0 - 1, mid_y, w + 2, 1, trim_dark))
                s.append(_rect(x0, mid_y + 1, w, 1, wall_lit, ' opacity="0.65"'))
        else:
            s.append(_rect(x0, wall_top, w, 1, lang_col, ' opacity="0.86"'))

    # Handcrafted roof archetypes
    if roof_h > 0:
        if arch in ("gable", "stone"):
            for r in range(roof_h):
                rw = max(2, int(round(w + 2 - ((w - 1) * (roof_h - 1 - r)) / max(1, roof_h - 1))))
                rx = int(round(bx - rw / 2))
                s.append(_rect(rx, top_y + r, rw, 1, roof_lit if r < 2 else roof_main))
                if rw > 4:
                    s.append(_rect(rx + int(round(rw * 0.65)), top_y + r, math.ceil(rw * 0.35), 1, roof_lit))
            s.append(_rect(bx - 2, top_y, 5, 1, p["cnSnow"]))
            s.append(_rect(x0 - 1, wall_top - 1, 3, 1, p["cnSnow"]))
            s.append(_rect(x0 + w - 2, wall_top - 1, 3, 1, p["cnSnow"]))
            if roof_h >= 5:
                s.append(_rect(x0 + 3, top_y + 1, 2, 4, trim_dark))
                s.append(_rect(x0 + 3, top_y, 2, 1, p["cnSnow"]))
        elif arch == "stepped":
            steps = min(4, roof_h)
            step_h = max(1, roof_h // steps)
            for st in range(steps):
                sw = max(4, int(round(w * (1 - st * 0.22))))
                sy = max(top_y, wall_top - (st + 1) * step_h)
                sx = int(round(bx - sw / 2))
                s.append(_rect(sx, sy, sw, max(1, min(step_h + 1, base_y - sy)), wall_mid))
                s.append(_rect(sx, sy, sw, 1, p["cnSnow"]))
            if roof_h >= 5:
                s.append(_rect(bx - 1, top_y + 2, 3, 3, lang_col, ' class="a-win-a"'))
        elif arch == "mansard":
            s.append(_rect(x0 - 1, wall_top - min(2, roof_h), w + 2, min(2, roof_h), roof_main))
            if roof_h > 2:
                s.append(_rect(x0 + 1, top_y + 1, w - 2, roof_h - 2, roof_main))
            s.append(_rect(x0 + 2, top_y, w - 4, 1, p["cnSnow"]))
            s.append(_rect(x0 + 2, top_y + 1 if roof_h > 1 else top_y, w - 4, 1, lang_col, ' opacity="0.90"'))
            d1, d2 = x0 + 3, x0 + w - 6
            if roof_h >= 5 and d2 > d1 + 3:
                s.append(_rect(d1, wall_top - 4, 3, 3, trim_dark))
                s.append(_rect(d1 + 1, wall_top - 3, 1, 2, lang_col))
                s.append(_rect(d2, wall_top - 4, 3, 3, trim_dark))
                s.append(_rect(d2 + 1, wall_top - 3, 1, 2, lang_col))
        elif arch == "warehouse":
            s.append(_rect(x0 - 1, wall_top - min(3, roof_h), w + 2, min(3, roof_h), "#24354a"))
            if roof_h >= 4:
                s.append(_rect(x0 + 1, top_y + 1, w - 2, 2, "#3a5373"))
                s.append(_rect(bx - 3, top_y, 6, 3, roof_lit))
                s.append(_rect(bx - 1, top_y + 1, 2, 2, lang_col))
                s.append(_rect(x0 + 1, top_y + 1, w - 2, 1, p["cnSnow"]))
        elif arch == "turret":
            for r in range(roof_h):
                rw = max(1, int(round(1 + ((w + 1) * r) / max(1, roof_h - 1))))
                col = lang_col if r < 3 else (roof_lit if r % 2 else roof_main)
                s.append(_rect(int(round(bx - rw / 2)), top_y + r, rw, 1, col))
            s.append(_rect(bx, top_y - 2, 1, 2, lang_col))
        elif arch == "guildhall":
            for r in range(roof_h):
                rw = max(4, int(round(w + 2 - ((w - 2) * (roof_h - 1 - r)) / max(1, roof_h - 1))))
                s.append(_rect(int(round(bx - rw / 2)), top_y + r, rw, 1, roof_lit if r < 3 else roof_main))
            s.append(_rect(bx - 2, top_y, 5, 1, p["cnSnow"]))
            if wall_h >= 12:
                s.append(_rect(bx - 3, wall_top + 3, 7, 6, trim_dark))
                s.append(_rect(bx - 2, wall_top + 4, 5, 4, "#fff2c4", ' class="a-win-a"'))
                s.append(_rect(bx, wall_top + 5, 1, 2, trim_dark))
        elif arch == "campanile":
            belfry_w = max(12, w - 6)
            bx0 = int(round(bx - belfry_w / 2))
            if roof_h >= 10:
                s.append(_rect(bx0, top_y + 5, belfry_w, roof_h - 5, wall_lit))
                s.append(_rect(bx0, top_y + 5, 2, roof_h - 5, wall_sh))
                s.append(_rect(bx - 4, top_y + 6, 2, 5, "#fff6d8", ' class="a-win-a"'))
                s.append(_rect(bx - 1, top_y + 6, 2, 5, "#ffe49e"))
                s.append(_rect(bx + 2, top_y + 6, 2, 5, "#fff6d8", ' class="a-win-b"'))
                s.append(_rect(bx0 - 2, top_y + 4, belfry_w + 4, 1, roof_lit))
                s.append(_rect(bx0, top_y + 2, belfry_w, 2, roof_main))
                s.append(_rect(bx - 3, top_y, 7, 2, roof_lit))
                s.append(_rect(bx - 2, top_y, 5, 1, p["cnSnow"]))
                s.append(_rect(bx, top_y - 6, 1, 6, p["gold"]))
                s.append(f'<rect x="{bx}" y="{top_y - 7}" width="1" height="1" fill="#ffffff" class="a-pulse"/>')
            else:
                s.append(_rect(x0, top_y, w, roof_h, roof_main))
                s.append(_rect(bx, top_y - 4, 1, 4, p["gold"]))

    # Lived-in asymmetric windows
    start_y = wall_top + 12 if arch == "guildhall" else wall_top + 3
    end_y = base_y - 8 if arch == "warehouse" else base_y - 4
    cols = max(2, (w - 5) // 5)
    c_step = max(4, (w - 4) // cols)
    row_idx = 0
    wy = start_y
    while wy + 3 <= end_y:
        for ci in range(cols):
            wx = x0 + 3 + ci * c_step
            hval = (seed * 23 + row_idx * 13 + ci * 7) % 11
            is_lit = (arch == "campanile" and row_idx < 3) or (hval < 7)
            wh = 4 if (row_idx == 0 and arch in ("turret", "campanile") and wy + 4 <= end_y) else 3
            ww = 3 if (ci == 0 and row_idx == 1 and w >= 20) else 2
            s.append(_rect(wx - 1, wy - 1, ww + 2, wh + 2, trim_dark))
            if is_lit:
                bright = hval in (0, 3)
                wc = "#fff4cc" if (bright and lang_col == p["lantern"]) else lang_col
                cls = "a-win-a" if ((seed + row_idx + ci) % 3 == 0) else ("a-win-b" if ((seed + row_idx + ci) % 5 == 0) else "")
                cls_attr = f' class="{cls}"' if cls else ""
                op = "0.96" if is_dark else "0.90"
                s.append(f'<rect x="{wx}" y="{wy}" width="{ww}" height="{wh}" fill="{wc}" opacity="{op}"{cls_attr}/>')
                s.append(_rect(wx - 1, wy + wh + 1, ww + 2, 1, wc, ' opacity="0.28"'))
            else:
                s.append(_rect(wx, wy, ww, wh, "#152030" if is_dark else "#7b8794"))
        wy += 6
        row_idx += 1

    if arch != "warehouse" and wall_h >= 14 and (seed % 2 == 1):
        s.append(_rect(bx - 2, base_y - 6, 4, 4, trim_dark))
        s.append(_rect(bx - 1, base_y - 5, 2, 3, lang_col, ' opacity="0.78"'))

    final_top = top_y - 7 if (arch == "campanile" and roof_h >= 10) else top_y
    return "".join(s), final_top


def render_commit_city_svg(stats: Dict[str, Any], mode: str) -> str:
    """Render deterministic Commit City SVG for 'light' or 'dark'."""
    if mode not in ("light", "dark"):
        raise ValueError(f"Unsupported mode: {mode}")
    validate_stats(stats)

    p = COMMIT_PALETTES[mode]
    is_dark = mode == "dark"
    year = stats["year"]
    total = stats["total_public_commits"]
    as_of_utc = stats["as_of_utc"]
    peak_month = stats["peak_month"]
    months_data = stats["months"]
    max_commits = max((m["commits"] for m in months_data), default=0)

    px: List[str] = []

    # 1. 5-band pixel-dithered sky
    sb = (
        ["#0d1117", "#111b2b", "#172740", "#213958", "#2f4e70"]
        if is_dark
        else ["#cfe0ec", "#dde9ef", "#eaeef0", "#f4f0e7", "#faf4e8"]
    )
    px.append(_rect(0, 0, 320, 16, sb[0]))
    px.append(_rect(0, 16, 320, 16, sb[1]))
    px.append(_rect(0, 32, 320, 16, sb[2]))
    px.append(_rect(0, 48, 320, 16, sb[3]))
    px.append(_rect(0, 64, 320, 12, sb[4]))
    for bi, by in enumerate((16, 32, 48, 64)):
        px.append(f'<line x1="0" y1="{by - 2}.5" x2="320" y2="{by - 2}.5" stroke="{sb[bi + 1]}" stroke-dasharray="1 3"/>')
        px.append(f'<line x1="0" y1="{by - 1}.5" x2="320" y2="{by - 1}.5" stroke="{sb[bi + 1]}" stroke-dasharray="1 1"/>')
        px.append(f'<line x1="1" y1="{by}.5" x2="320" y2="{by}.5" stroke="{sb[bi]}" stroke-dasharray="1 3"/>')

    # 2. Crescent Moon + Stars + Night/Day Birds
    if is_dark:
        mx, my = 244, 16
        px.append(_dither_glow(mx, my, 16, "#7ea8cf", 0.24))
        px.append(_rect(mx - 4, my - 4, 9, 9, "#e4effa"))
        px.append(_rect(mx - 5, my - 2, 11, 5, "#e4effa"))
        px.append(_rect(mx - 2, my - 5, 5, 11, "#e4effa"))
        px.append(_rect(mx - 1, my - 4, 6, 7, sb[1]))
        stars = (
            (18, 10, True), (52, 8, False), (88, 13, False), (132, 9, True),
            (178, 12, False), (208, 8, False), (304, 13, True),
            (40, 22, False), (162, 21, False), (298, 23, False),
        )
        for i, (sx, sy, cross) in enumerate(stars):
            cls = "a-win-a" if (i % 2) else "a-win-b"
            op = 0.42 + (i % 3) * 0.22
            px.append(f'<rect x="{sx}" y="{sy}" width="1" height="1" fill="#eef6ff" opacity="{op:.2f}" class="{cls}"/>')
            if cross:
                px.append(f'<rect x="{sx - 1}" y="{sy}" width="3" height="1" fill="#eef6ff" opacity="0.28" class="{cls}"/>')
                px.append(f'<rect x="{sx}" y="{sy - 1}" width="1" height="3" fill="#eef6ff" opacity="0.28" class="{cls}"/>')

    b_col = "#58789e" if is_dark else "#536878"
    for bx_b, by_b, dly in ((212, 24, 0.0), (224, 29, -0.35)):
        px.append(
            f'<g class="a-bird" style="animation-delay:{dly - 4:.1f}s">'
            f'<g class="a-flap-a" style="animation-delay:{dly:.2f}s">'
            f'{_rect(bx_b, by_b, 1, 1, b_col)}{_rect(bx_b + 1, by_b + 1, 1, 1, b_col)}'
            f'{_rect(bx_b + 2, by_b + 2, 1, 1, b_col)}{_rect(bx_b + 3, by_b + 1, 1, 1, b_col)}'
            f'{_rect(bx_b + 4, by_b, 1, 1, b_col)}</g>'
            f'<g class="a-flap-b" opacity="0" style="animation-delay:{dly:.2f}s">'
            f'{_rect(bx_b, by_b + 1, 2, 1, b_col)}{_rect(bx_b + 2, by_b + 2, 1, 1, b_col)}'
            f'{_rect(bx_b + 3, by_b + 1, 2, 1, b_col)}</g></g>'
        )

    # 3. Distant Alpine Ridge Silhouette + Valley Mist
    def draw_hill(hx: int, hy: int, hw: int, hh: int, col: str) -> str:
        hs = []
        for i in range(hh):
            w_row = int(round(hw * (0.30 + (0.70 * i) / hh)))
            hs.append(_rect(hx - w_row / 2, hy + i, w_row, 1, col))
        return "".join(hs)

    px.append(draw_hill(64, 38, 120, 28, p["farHill"]))
    px.append(draw_hill(172, 34, 144, 32, p["farHill"]))
    px.append(draw_hill(276, 40, 112, 26, p["farHill"]))
    mist_op = "0.14" if is_dark else "0.22"
    px.append(f'<g class="a-mist-a" opacity="{mist_op}">{_rect(20, 56, 62, 1, "#9ab8d4")}{_rect(180, 52, 74, 1, "#9ab8d4")}</g>')
    px.append(draw_hill(118, 48, 108, 19, p["midHill"]))
    px.append(draw_hill(230, 47, 116, 20, p["midHill"]))

    # 4. Stone Waterfront Promenade & Rippled Canal (y=79..110)
    px.append(_rect(0, 68, 320, 11, p["promenade"]))
    px.append(_rect(0, 79, 320, 2, p["cnBridgeHi"]))
    px.append(_rect(0, 81, 320, 2, p["waterDeep"]))
    px.append(_rect(0, 83, 320, 27, p["water"]))
    for qx in range(2, 318, 9):
        px.append(_rect(qx, 79, 1, 2, p["quayJoint"]))
    px.append(_rect(80, 77, 9, 4, p["cnBridge"]) + _rect(82, 78, 5, 2, p["cnBridgeHi"]))
    px.append(_rect(231, 77, 9, 4, p["cnBridge"]) + _rect(233, 78, 5, 2, p["cnBridgeHi"]))

    def lantern(lx: int, ly: int, cls: str = "a-win-a") -> str:
        return (
            _dither_glow(lx, ly + 1, 4, p["lantern"], 0.30 if is_dark else 0.18)
            + _rect(lx, ly - 1, 1, 1, p["cnPillar"])
            + f'<rect x="{lx - 1}" y="{ly}" width="3" height="3" fill="{p["rose"]}" class="{cls}"/>'
            + f'<rect x="{lx}" y="{ly + 1}" width="1" height="1" fill="{p["lanternCore"]}" class="{cls}"/>'
        )

    # 5. 12 equidistant months (strict linear height: n==0 -> height 0 quiet snowy quay pad)
    peak_marks: List[Tuple[int, int]] = []
    chimney_spots: List[Tuple[int, int, float]] = []

    for idx, m_entry in enumerate(months_data):
        m_name = m_entry["month"]
        commits = m_entry["commits"]
        mx = MONTH_X[idx]
        is_peak = peak_month is not None and m_name == peak_month and commits > 0
        lang_col = _lang_color(m_entry.get("dominant_lang"), p) if commits > 0 else p["zeroTick"]

        if commits == 0 or max_commits == 0:
            # Strict linear height 0: quiet winter snowy quay pad + mooring bollard (no building, no canal spillover)
            px.append(_rect(mx - 6, 78, 12, 1, p["cnSnow"]))
            px.append(_rect(mx - 1, 77, 2, 2, p["cnBridge"]))
            px.append(_rect(mx - 1, 77, 2, 1, p["cnBridgeHi"]))
            # Gentle calm water shimmer beneath quay
            if idx % 2 == 0:
                px.append(
                    f'<rect x="{mx - 3}" y="86" width="6" height="1" fill="{p["waterHi"]}" '
                    f'opacity="0.34" class="a-water" style="animation-delay:{(idx * 0.29) % 3.0:.2f}s"/>'
                )
            continue

        target_h = max(1, int(round((commits / max_commits) * 60)))
        w = 22 if is_peak else (20 if target_h >= 24 else 19)
        arch = "campanile" if is_peak else ARCH_BY_MONTH.get(m_name, "mansard")
        tower_svg, top_y = _build_artisan_tower(mx, 79, w, target_h, lang_col, arch, idx + 1, p, is_dark)
        px.append(tower_svg)

        if is_peak:
            px.append(lantern(int(round(mx - w / 2)) - 2, 72, "a-win-a"))
            px.append(lantern(int(round(mx + w / 2)) + 1, 72, "a-win-b"))
            peak_marks.append((mx, top_y))
        else:
            px.append(lantern(int(round(mx - w / 2)) - 2, 72, "a-win-a"))
            chimney_spots.append((mx - 5, max(18, top_y - 2), -1.4 * (idx % 3)))

        # Height-proportional undulating canal reflections
        refl_depth = max(5, min(25, int(round(target_h * 0.42))))
        for dy in range(0, refl_depth, 2):
            y_pos = 84 + dy
            if y_pos > 108:
                break
            frac = 1.0 - dy / refl_depth
            jitter = (((idx + 1) * 7 + dy * 3) % 5) - 2
            rw = max(3, int(round((w * 0.65) * (0.38 + 0.62 * frac))) - (2 if dy % 4 == 0 else 0))
            rx = int(round(mx - rw / 2 + jitter))
            op = 0.14 + 0.48 * frac
            delay = (idx * 0.31 + dy * 0.14) % 3.2
            px.append(
                f'<rect x="{rx}" y="{y_pos}" width="{rw}" height="1" fill="{lang_col}" '
                f'opacity="{op:.2f}" class="a-water" style="animation-delay:{delay:.2f}s"/>'
            )
            if rw >= 9 and dy % 4 == 2:
                px.append(
                    f'<rect x="{rx + 2}" y="{y_pos}" width="2" height="1" fill="#fff6d8" '
                    f'opacity="{0.28 * frac:.2f}" class="a-water"/>'
                )

    # Alley lamp post
    px.append(_rect(84, 71, 1, 8, p["cnBridgeHi"]) + lantern(84, 70, "a-win-b"))

    # Gentle chimney smoke only above actual buildings
    for sx, sy, dly in chimney_spots:
        px.append(f'<g class="a-chimney" style="animation-delay:{dly:.1f}s">{_rect(sx, sy, 2, 1, "#dbe8f5", " opacity=\"0.5\"")}</g>')

    # Canal lantern boats
    def draw_boat(bx_b: int, by_b: int, delay: float) -> str:
        return (
            f'<g class="a-canal-boat" style="animation-delay:{delay:.1f}s">'
            + _rect(bx_b, by_b, 13, 2, p["boat"])
            + _rect(bx_b + 2, by_b + 2, 9, 1, p["boat"])
            + _rect(bx_b + 4, by_b - 3, 5, 3, p["cnRoof"])
            + _rect(bx_b + 5, by_b - 4, 3, 1, p["cnSnow"])
            + f'<rect x="{bx_b + 11}" y="{by_b - 2}" width="1" height="2" fill="{p["lantern"]}" class="a-win-a"/>'
            + f'<rect x="{bx_b + 9}" y="{by_b + 4}" width="4" height="1" fill="{p["lantern"]}" opacity="0.45" class="a-water"/>'
            + "</g>"
        )

    px.append(draw_boat(48, 102, 0.0) + draw_boat(206, 98, -5.2))

    # Winter swaying willows
    def draw_willow(tx: int, ty: int, dly: float) -> str:
        f1, f2 = "#486070", "#dce8f4"
        ws = [
            _rect(tx, ty - 10, 2, 10, p["wood"]),
            f'<g class="a-willow" style="animation-delay:{dly:.1f}s">',
            _rect(tx - 5, ty - 14, 12, 4, f1),
            _rect(tx - 3, ty - 16, 8, 2, f2),
        ]
        for i, dx in enumerate((-4, -1, 2, 5)):
            ws.append(_rect(tx + dx, ty - 10, 1, 4 + (i % 3), f1 if i % 2 == 0 else f2))
        ws.append("</g>")
        return "".join(ws)

    px.append(draw_willow(84, 79, -0.4) + draw_willow(160, 79, -1.7) + draw_willow(235, 79, -2.5))

    # Central Stone Arch Bridge + Lantern Figure
    b_x, b_y = 160, 99
    px.append(f'<rect x="{b_x - 6}" y="{b_y + 9}" width="12" height="1" fill="{p["lantern"]}" opacity="0.56" class="a-water"/>')
    px.append(_rect(b_x - 22, b_y + 2, 8, 5, p["cnBridge"]) + _rect(b_x + 15, b_y + 2, 8, 5, p["cnBridge"]) + _rect(b_x - 16, b_y - 1, 33, 5, p["cnBridge"]))
    px.append(_rect(b_x - 11, b_y - 4, 23, 4, p["cnBridgeHi"]) + _rect(b_x - 7, b_y - 6, 15, 2, p["cnSnow"]))
    px.append(_rect(b_x - 8, b_y + 2, 17, 5, p["water"]) + _rect(b_x - 6, b_y, 13, 2, p["water"]) + _rect(b_x - 3, b_y - 1, 7, 1, p["waterDeep"]))
    px.append(_rect(b_x - 15, b_y - 5, 2, 4, p["cnBridgeHi"]) + lantern(b_x - 15, b_y - 6, "a-win-a"))
    px.append(_rect(b_x + 14, b_y - 5, 2, 4, p["cnBridgeHi"]) + lantern(b_x + 14, b_y - 6, "a-win-b"))
    px.append(_dither_glow(b_x + 4, b_y - 11, 7, p["lantern"], 0.28) + _draw_lantern_figure(b_x - 5, b_y - 20, 0.90, mode))

    # Winter falling snow placed at in-canvas static coords so reduced-motion stays crisp and natural
    winter_wx: List[str] = []
    snow_fill = "#eef6ff" if is_dark else "#ffffff"
    for i in range(36):
        sx = (i * 29 + 11) % 308 + 6
        sy_static = (i * 17 + 7) % 66 + 4
        delay = -((i * 0.37) % 7.5)
        dur = 4.6 + (i % 5) * 1.2
        sz = 2 if (i % 5 == 0) else 1
        op = "0.90" if sz == 2 else "0.65"
        cls = "a-snow-a" if (i % 2) else "a-snow-b"
        winter_wx.append(
            f'<rect x="{sx}" y="{sy_static}" width="{sz}" height="{sz}" fill="{snow_fill}" '
            f'opacity="{op}" class="{cls}" style="animation-duration:{dur:.1f}s;animation-delay:{delay:.2f}s"/>'
        )

    # Timeline & single-line authoritative legend dock
    sans_font = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
    timeline: List[str] = [
        f'<rect x="0" y="330" width="960" height="118" fill="{p["dockBg"]}"/>',
        f'<line x1="0" y1="330" x2="960" y2="330" stroke="{p["dockLine"]}" stroke-width="1"/>',
    ]
    for idx, m_entry in enumerate(months_data):
        m_name = m_entry["month"]
        commits = m_entry["commits"]
        cx = MONTH_X[idx] * 3
        is_peak = peak_month is not None and m_name == peak_month and commits > 0
        c_col = _lang_color(m_entry.get("dominant_lang"), p) if commits > 0 else p["zeroTick"]
        stroke_col = p["peakCol"] if is_peak else c_col
        stroke_w = "2.5" if is_peak else "1.6"
        line_op = "1" if is_peak else ("0.78" if commits > 0 else "0.55")
        timeline.append(f'<line x1="{cx}" y1="322" x2="{cx}" y2="340" stroke="{stroke_col}" stroke-width="{stroke_w}" opacity="{line_op}"/>')
        timeline.append(f'<rect x="{cx - 5}" y="340" width="10" height="10" fill="{c_col}" shape-rendering="crispEdges"/>')
        label_fill = p["peakCol"] if is_peak else (p["hudText"] if commits > 0 else p["zeroText"])
        num_fill = p["peakCol"] if is_peak else (("#b8c6d6" if is_dark else p["hudMuted"]) if commits > 0 else p["zeroText"])
        m_label = f"★{m_name}" if is_peak else m_name
        timeline.append(
            f'<text x="{cx}" y="369" text-anchor="middle" fill="{label_fill}" font-size="15" '
            f'font-weight="{700 if is_peak else 600}" font-family="{sans_font}">{m_label}</text>'
        )
        timeline.append(
            f'<text x="{cx}" y="391" text-anchor="middle" fill="{num_fill}" font-size="{15.5 if is_peak else 14.5}" '
            f'font-weight="{700 if is_peak else 500}" font-family="{sans_font}">{commits}</text>'
        )
        if is_peak:
            timeline.append(f'<rect x="{cx - 17}" y="396" width="34" height="2" fill="{p["peakCol"]}" opacity="0.88"/>')

    peak_svg: List[str] = []
    for pk_x, pk_top_y in peak_marks:
        px3 = pk_x * 3
        py3 = max(20, pk_top_y * 3 - 14)
        peak_svg.append(
            "<g>"
            + _rect(px3 - 9, py3 - 1, 19, 3, p["gold"], ' opacity="0.35"')
            + _rect(px3 - 1, py3 - 9, 3, 19, p["gold"], ' opacity="0.35"')
            + _rect(px3 - 1, py3 - 7, 3, 15, p["peakCol"])
            + _rect(px3 - 7, py3 - 1, 15, 3, p["peakCol"])
            + _rect(px3 - 3, py3 - 3, 7, 7, "#fff3c4")
            + "</g>"
        )

    peak_legend = f"★ PEAK ({peak_month})" if peak_month else "★ PEAK (NONE)"
    total_legend = f"LINEAR HEIGHT · {year} PUBLIC COMMITS: {total:,} ({as_of_utc} UTC)"
    aria_peak = f", peak {peak_month}" if peak_month else ""
    aria_label = f"{year} PUBLIC COMMITS: {total:,} (as of {as_of_utc} UTC{aria_peak})"

    timeline.append(f'<line x1="16" y1="408" x2="944" y2="408" stroke="{p["dockLine"]}" stroke-width="1" opacity="0.65"/>')
    timeline.append(
        f'<rect x="20" y="422" width="12" height="12" fill="{p["lantern"]}" shape-rendering="crispEdges"/>'
        f'<text x="38" y="433" fill="{p["hudText"]}" font-size="14" font-weight="700" font-family="{sans_font}">TS</text>'
        f'<rect x="76" y="422" width="12" height="12" fill="{p["cyan"]}" shape-rendering="crispEdges"/>'
        f'<text x="94" y="433" fill="{p["hudText"]}" font-size="14" font-weight="700" font-family="{sans_font}">PY</text>'
        f'<rect x="132" y="422" width="12" height="12" fill="{p["mint"]}" shape-rendering="crispEdges"/>'
        f'<text x="150" y="433" fill="{p["hudText"]}" font-size="14" font-weight="700" font-family="{sans_font}">RUST</text>'
        f'<rect x="206" y="422" width="12" height="12" fill="{p["rose"]}" shape-rendering="crispEdges"/>'
        f'<text x="224" y="433" fill="{p["hudText"]}" font-size="14" font-weight="700" font-family="{sans_font}">C++</text>'
        f'<text x="274" y="433" fill="{p["peakCol"]}" font-size="14" font-weight="700" font-family="{sans_font}">{peak_legend}</text>'
        f'<text x="940" y="433" text-anchor="end" fill="{p["hudText"]}" font-size="14" font-weight="700" font-family="{sans_font}">{total_legend}</text>'
    )

    style_block = """
  <style>
    text { text-rendering: geometricPrecision; }
    @keyframes winFlickerA { 0%, 52% { opacity: 1; } 58%, 74% { opacity: 0.35; } 80%, 100% { opacity: 1; } }
    @keyframes winFlickerB { 0%, 34% { opacity: 0.38; } 40%, 82% { opacity: 1; } 88%, 100% { opacity: 0.38; } }
    @keyframes calmPulse { 0%, 100% { opacity: 0.42; } 50% { opacity: 1; } }
    @keyframes waterGlide { 0%, 100% { transform: translateX(-1px); opacity: 0.55; } 50% { transform: translateX(1.5px); opacity: 0.90; } }
    @keyframes valleyMistDrift { 0% { transform: translateX(-120px); } 100% { transform: translateX(340px); } }
    @keyframes birdGlide { 0% { transform: translate(0px, 0px); opacity: 0; } 8% { opacity: 0.85; } 90% { opacity: 0.80; } 100% { transform: translate(-150px, -18px); opacity: 0; } }
    @keyframes birdFlapA { 0%, 49% { opacity: 1; } 50%, 100% { opacity: 0; } }
    @keyframes birdFlapB { 0%, 49% { opacity: 0; } 50%, 100% { opacity: 1; } }
    @keyframes boatDriftSlow { 0%, 100% { transform: translate(0px, 0px); } 50% { transform: translate(14px, -0.8px); } }
    @keyframes willowSway { 0%, 100% { transform: skewX(-2deg); } 50% { transform: skewX(2.5deg); } }
    @keyframes chimneyPuff { 0% { transform: translate(0px, 0px); opacity: 0; } 18% { opacity: 0.58; } 72% { opacity: 0.34; } 100% { transform: translate(5px, -16px); opacity: 0; } }
    @keyframes snowDriftA { 0% { transform: translate(8px, -48px); opacity: 0; } 15% { opacity: 0.90; } 85% { opacity: 0.82; } 100% { transform: translate(-14px, 56px); opacity: 0; } }
    @keyframes snowDriftB { 0% { transform: translate(5px, -44px); opacity: 0; } 18% { opacity: 0.72; } 85% { opacity: 0.65; } 100% { transform: translate(-10px, 54px); opacity: 0; } }
    .a-win-a { animation: winFlickerA 5.8s ease-in-out infinite; }
    .a-win-b { animation: winFlickerB 7.2s ease-in-out infinite; }
    .a-pulse { animation: calmPulse 2.6s ease-in-out infinite; }
    .a-water { animation: waterGlide 3.8s ease-in-out infinite; }
    .a-mist-a { animation: valleyMistDrift 54s linear -12s infinite; }
    .a-bird { animation: birdGlide 22s linear infinite; }
    .a-flap-a { animation: birdFlapA 0.72s steps(1) infinite; }
    .a-flap-b { animation: birdFlapB 0.72s steps(1) infinite; }
    .a-canal-boat { animation: boatDriftSlow 11s ease-in-out infinite; }
    .a-willow { transform-box: fill-box; transform-origin: 50% 0%; animation: willowSway 4.6s ease-in-out infinite; }
    .a-chimney { animation: chimneyPuff 5.2s ease-out infinite; }
    .a-snow-a { animation: snowDriftA 6.4s linear infinite; }
    .a-snow-b { animation: snowDriftB 7.6s linear infinite; }
    @media (prefers-reduced-motion: reduce) {
      .a-win-a, .a-win-b, .a-pulse, .a-water, .a-mist-a, .a-bird, .a-flap-a, .a-flap-b,
      .a-canal-boat, .a-willow, .a-chimney, .a-snow-a, .a-snow-b {
        animation: none !important;
      }
      .a-bird { transform: translate(-56px, -6px); opacity: 0.85; }
      .a-flap-a { opacity: 1; }
      .a-flap-b { opacity: 0; }
      .a-mist-a { transform: translateX(0px); }
      .a-canal-boat { transform: translate(6px, 0px); }
      .a-chimney { transform: translate(2px, -6px); opacity: 0.45; }
      .a-snow-a, .a-snow-b { transform: none; }
    }
  </style>""".strip("\n")

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="960" height="448" viewBox="0 0 960 448" '
        f'shape-rendering="crispEdges" role="img" aria-label="{aria_label}">\n'
        f'{style_block}\n'
        f'  <svg x="0" y="0" width="960" height="330" viewBox="0 0 320 110" shape-rendering="crispEdges">\n'
        f'    {"".join(px)}\n'
        f'    <g class="winter-snow">{"".join(winter_wx)}</g>\n'
        f'  </svg>\n'
        f'  {"".join(peak_svg)}\n'
        f'  {"".join(timeline)}\n'
        f'</svg>\n'
    )


# ---------------------------------------------------------------------------
# README targeted synchronization (leaves all non-target bytes untouched)
# ---------------------------------------------------------------------------

def _replace_anchor(content: str, anchor: str, new_value: str) -> str:
    pattern = re.compile(
        rf"(<!--\s*stats:{re.escape(anchor)}\s*-->)(.*?)(<!--\s*/stats:{re.escape(anchor)}\s*-->)",
        re.S,
    )
    if not pattern.search(content):
        return content
    return pattern.sub(lambda m: f"{m.group(1)}{new_value}{m.group(3)}", content)


def update_readme_content(content: str, stats: Dict[str, Any], *, is_zh: bool = False) -> str:
    """Update only stats-anchored fields in README while leaving all other bytes identical."""
    updated = content
    for repo in stats["repositories"]:
        name = repo["name"]
        stars = repo["stars"]
        fallback = repo.get("fallback_tag")
        if stars > 0 or not fallback:
            badge = f"★{stars}"
        else:
            badge = str(fallback)
        updated = _replace_anchor(updated, f"star:{name}", badge)

    year = stats["year"]
    total = stats["total_public_commits"]
    total_contribs = stats["total_public_contributions"]
    as_of = stats["as_of_utc"]
    peak = stats["peak_month"] or "NONE"
    peak_commits = 0
    for m in stats["months"]:
        if m["month"] == peak:
            peak_commits = m["commits"]
            break

    updated = _replace_anchor(updated, "year", str(year))
    updated = _replace_anchor(updated, "commits:total", f"{total:,}")
    updated = _replace_anchor(updated, "contributions:total", f"{total_contribs:,}")
    updated = _replace_anchor(updated, "commits:as_of", as_of)
    updated = _replace_anchor(updated, "commits:peak", peak)
    updated = _replace_anchor(updated, "commits:peak_count", f"{peak_commits:,}")

    # Update Commit City <img alt="..."> strictly for commit total, year & date
    if is_zh:
        alt_replacement = f"{year} PUBLIC COMMITS: {total:,}（统计截至 {as_of} UTC；峰值 {peak}：{peak_commits:,}）"
    else:
        alt_replacement = f"{year} PUBLIC COMMITS: {total:,} (as of {as_of} UTC; peak {peak}: {peak_commits:,})"
    updated = re.sub(
        r'(<img src="\./assets/commit-city-light\.svg" alt=")([^"]*)(")',
        lambda m: f"{m.group(1)}{alt_replacement}{m.group(3)}",
        updated,
    )
    return updated


# ---------------------------------------------------------------------------
# Atomic multi-file write with full rollback
# ---------------------------------------------------------------------------

def atomic_write_files(
    file_map: Dict[Path, bytes],
    *,
    fail_on_path: Optional[Path] = None,
) -> List[Path]:
    """Atomically write all files in file_map; roll back all changes on any error."""
    backups: Dict[Path, Optional[bytes]] = {}
    for target in file_map:
        backups[target] = target.read_bytes() if target.exists() else None

    changed: List[Path] = []
    temp_paths: List[Path] = []
    replaced: List[Path] = []

    try:
        for target, payload in file_map.items():
            if backups[target] == payload:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if fail_on_path is not None and target.resolve() == fail_on_path.resolve():
                raise OSError(f"Simulated write failure on {target}")
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=str(target.parent))
            tmp_path = Path(tmp_name)
            temp_paths.append(tmp_path)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            temp_paths.remove(tmp_path)
            replaced.append(target)
            changed.append(target)
    except Exception as exc:
        # Clean up any leftover temporary files
        for tp in temp_paths:
            try:
                if tp.exists():
                    tp.unlink()
            except OSError:
                pass
        # Roll back every already-replaced file byte-for-byte
        for target in reversed(replaced):
            orig = backups[target]
            try:
                if orig is None:
                    if target.exists():
                        target.unlink()
                else:
                    fd, rb_name = tempfile.mkstemp(prefix=".rb-", suffix=".part", dir=str(target.parent))
                    rb_path = Path(rb_name)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(orig)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(rb_path, target)
            except OSError:
                pass
        raise AtomicWriteError(f"Failed during atomic write (rolled back {len(replaced)} file(s)): {exc}") from exc

    return changed


# ---------------------------------------------------------------------------
# End-to-end synchronization pipeline
# ---------------------------------------------------------------------------

def sync_profile(
    root_dir: Path,
    stats: Dict[str, Any],
    *,
    write_json: bool = False,
    fail_on_path: Optional[Path] = None,
) -> List[Path]:
    """Validate stats, render both Commit City SVGs, update READMEs, and write atomically."""
    validate_stats(stats)

    light_svg = render_commit_city_svg(stats, "light")
    dark_svg = render_commit_city_svg(stats, "dark")

    # Verify generated SVGs parse as valid XML before touching disk
    try:
        ET.fromstring(light_svg)
        ET.fromstring(dark_svg)
    except ET.ParseError as exc:
        raise PayloadFormatError(f"Generated Commit City SVG is invalid XML: {exc}") from exc

    file_map: Dict[Path, bytes] = {
        root_dir / "assets" / "commit-city-light.svg": light_svg.encode("utf-8"),
        root_dir / "assets" / "commit-city-dark.svg": dark_svg.encode("utf-8"),
    }

    if write_json:
        json_text = json.dumps(stats, indent=2, ensure_ascii=False) + "\n"
        file_map[root_dir / "data" / "profile-stats.json"] = json_text.encode("utf-8")

    en_readme = root_dir / "README.md"
    if en_readme.exists():
        orig_en = en_readme.read_text(encoding="utf-8")
        new_en = update_readme_content(orig_en, stats, is_zh=False)
        file_map[en_readme] = new_en.encode("utf-8")

    zh_readme = root_dir / "README.zh-CN.md"
    if zh_readme.exists():
        orig_zh = zh_readme.read_text(encoding="utf-8")
        new_zh = update_readme_content(orig_zh, stats, is_zh=True)
        file_map[zh_readme] = new_zh.encode("utf-8")

    return atomic_write_files(file_map, fail_on_path=fail_on_path)


def load_stats_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise PayloadFormatError(f"Input stats file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        raise PayloadFormatError(f"Input stats file is empty: {path}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PayloadFormatError(f"Malformed JSON in {path}: {exc}") from exc
    return validate_stats(data)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministically regenerate Commit City SVGs and sync README profile stats."
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--input", type=Path, help="Offline JSON snapshot path (e.g. data/profile-stats.json).")
    mode_group.add_argument("--live", action="store_true", help="Fetch live public stats from GitHub REST + GraphQL APIs.")
    parser.add_argument("--root", type=Path, default=None, help="Repository root directory (defaults to parent of scripts/).")
    parser.add_argument("--owner", default="Qua-Drant", help="GitHub username for --live mode.")
    parser.add_argument("--year", type=int, default=None, help="Contribution year for --live mode (default: current UTC year).")
    parser.add_argument("--as-of", default=None, help="Override UTC end date (YYYY-MM-DD) for --live mode.")
    parser.add_argument("--write-json", action="store_true", help="Also write normalized stats JSON in --input mode.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    root_dir = (args.root or Path(__file__).resolve().parent.parent).resolve()

    try:
        if args.live:
            snapshot = root_dir / "data" / "profile-stats.json"
            try:
                previous: Optional[Dict[str, Any]] = load_stats_file(snapshot)
            except ProfileUpdateError as exc:
                print(f"WARNING [{exc.code}] previous snapshot unusable, no fallback values: {exc}", file=sys.stderr)
                previous = None
            if previous is None:
                stats = fetch_live_stats(owner=args.owner, year=args.year, as_of_utc=args.as_of)
            else:
                stats = fetch_live_stats_with_fallback(
                    previous, owner=args.owner, year=args.year, as_of_utc=args.as_of
                )
            changed = sync_profile(root_dir, stats, write_json=True)
        else:
            input_path = args.input if args.input.is_absolute() else (root_dir / args.input)
            stats = load_stats_file(input_path)
            changed = sync_profile(root_dir, stats, write_json=args.write_json)
    except ProfileUpdateError as exc:
        print(f"ERROR [{exc.code}]: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK: {stats['year']} public commits={stats['total_public_commits']} "
        f"(as of {stats['as_of_utc']} UTC, peak={stats['peak_month']}); "
        f"updated {len(changed)} file(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
