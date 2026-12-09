#!/usr/bin/env python3
"""Rewrite this profile README's merged-contributions section with GitHub GraphQL.

The scheduled workflow runs daily. PR pages include repository star counts, avoiding
one separate API request per repository. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

AUTHOR = "jay23606"
EXCLUDE = ["-user:jay23606", "-org:UltraSignup1"]  # own repositories, and the employer's organisation
SEARCH_QUERY = f"is:pr is:merged author:{AUTHOR} {' '.join(EXCLUDE)}"
MAX_SEARCH_RESULTS = 1000  # GitHub search's result cap
RETRY_DELAYS = (30, 60, 120)
GRAPHQL_QUERY = """
query($searchQuery: String!, $cursor: String) {
  search(query: $searchQuery, type: ISSUE, first: 100, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number
        title
        url
        closedAt
        repository {
          nameWithOwner
          stargazerCount
        }
      }
    }
  }
}
"""
START, END = "<!-- contributions:start -->", "<!-- contributions:end -->"
TOP = 5  # repositories named in the summary line
README = Path(__file__).resolve().parent.parent / "README.md"


def _is_rate_limit_error(message: str) -> bool:
    lowered = message.lower()
    return "rate limit" in lowered or "abuse detection" in lowered


def _graphql_page(cmd: list[str]) -> dict:
    """Run one GraphQL page, retrying rate limits and preserving useful CLI errors."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            try:
                payload = json.loads(result.stdout or "{}")
            except json.JSONDecodeError as exc:
                raise RuntimeError("GitHub GraphQL returned invalid JSON") from exc
            errors = payload.get("errors") or []
            if errors:
                detail = "; ".join(error.get("message", str(error)) for error in errors)
                if _is_rate_limit_error(detail) and attempt < len(RETRY_DELAYS):
                    delay = RETRY_DELAYS[attempt]
                    print(f"GitHub rate limit reached; retrying in {delay}s.", file=sys.stderr)
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"GitHub GraphQL query failed: {detail}")
            return payload

        detail = (result.stderr or result.stdout).strip() or f"exit code {result.returncode}"
        if _is_rate_limit_error(detail) and attempt < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[attempt]
            print(f"GitHub rate limit reached; retrying in {delay}s.", file=sys.stderr)
            time.sleep(delay)
            continue
        raise RuntimeError(f"GitHub GraphQL request failed: {detail}")
    raise AssertionError("unreachable")


def _search_prs(search_query: str) -> tuple[int, list[dict]]:
    """Fetch one search result, splitting responsibility to caller above 1,000."""
    prs = []
    cursor = None
    expected_count = None
    while True:
        cmd = ["gh", "api", "graphql", "-f", f"query={GRAPHQL_QUERY}",
               "-F", f"searchQuery={search_query}"]
        if cursor is not None:
            cmd.extend(["-F", f"cursor={cursor}"])
        payload = _graphql_page(cmd)
        try:
            search = payload["data"]["search"]
            page_info = search["pageInfo"]
        except (KeyError, TypeError) as exc:
            raise RuntimeError("GitHub GraphQL response omitted search pagination data") from exc

        if expected_count is None:
            expected_count = search.get("issueCount", 0)
            if expected_count > MAX_SEARCH_RESULTS:
                return expected_count, []
        prs.extend(pr for pr in search.get("nodes", []) if pr is not None)
        if not page_info.get("hasNextPage"):
            return expected_count or 0, prs

        next_cursor = page_info.get("endCursor")
        if not next_cursor or next_cursor == cursor:
            raise RuntimeError("GitHub GraphQL returned an invalid pagination cursor")
        cursor = next_cursor


def _fetch_date_range(start: date, end: date) -> list[dict]:
    """Fetch a bounded date window, recursively splitting windows over search's cap."""
    query = f"{SEARCH_QUERY} merged:{start.isoformat()}..{end.isoformat()}"
    count, prs = _search_prs(query)
    if count <= MAX_SEARCH_RESULTS:
        return prs
    if start >= end:
        raise RuntimeError(
            f"A single-day GitHub search still contains {count} merged PRs; "
            "cannot safely retrieve the complete history."
        )
    midpoint = start + (end - start) // 2
    return (
        _fetch_date_range(start, midpoint)
        + _fetch_date_range(midpoint + timedelta(days=1), end)
    )


GITLAB_QUERY = """
query($cursor: String) {
  currentUser {
    authoredMergeRequests(state: merged, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { iid webUrl mergedAt project { fullPath visibility starCount } }
    }
  }
}
"""


def gitlab_merged() -> list[dict]:
    """Merged GitLab merge requests on public projects, shaped like the GitHub rows. Needs GITLAB_TOKEN; without it, none."""
    if not os.environ.get("GITLAB_TOKEN"):
        return []
    rows, cursor = [], None
    while True:
        cmd = ["glab", "api", "graphql", "-f", f"query={GITLAB_QUERY}"]
        if cursor:
            cmd += ["-f", f"cursor={cursor}"]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        block = json.loads(out)["data"]["currentUser"]["authoredMergeRequests"]
        for node in block["nodes"]:
            project = node["project"]
            if project.get("visibility") != "public":
                continue  # private projects never appear in a public README
            rows.append({
                "number": node["iid"],
                "url": node["webUrl"],
                "closedAt": node["mergedAt"],
                "repository": {
                    "nameWithOwner": project["fullPath"],
                    "stargazerCount": project.get("starCount"),
                    "url": f"https://gitlab.com/{project['fullPath']}",
                },
            })
        if not block["pageInfo"]["hasNextPage"]:
            return rows
        cursor = block["pageInfo"]["endCursor"]


def merged_prs() -> list[dict]:
    """Fetch every merged PR in GraphQL batches, partitioning beyond 1,000 results, then add GitLab merge requests."""
    return _github_merged_prs() + gitlab_merged()


def _github_merged_prs() -> list[dict]:
    count, prs = _search_prs(SEARCH_QUERY)
    if count <= MAX_SEARCH_RESULTS:
        return prs
    # Search is capped at 1,000 results. Start with yearly windows to minimize
    # additional count probes, recursively splitting only unusually dense years.
    today = datetime.now(timezone.utc).date()
    results = []
    for year in range(2008, today.year + 1):
        start = date(year, 1, 1)
        end = min(date(year, 12, 31), today)
        results.extend(_fetch_date_range(start, end))
    return results


def cell(text: str) -> str:
    """One line, with pipes escaped so a title cannot break the table."""
    return " ".join(text.replace("|", "\\|").split())


BADGES = {  # repository -> badge shown in its row of the table
    "flisk-sh/run-my-agents": "[![Founding Contributor #5 @jay23606](https://img.shields.io/static/v1?label=%E2%9A%A1%20FOUNDING%20CONTRIBUTOR&message=%235%20of%20100%20%E2%80%A2%20%40jay23606&color=06b6d4&labelColor=07080f&style=for-the-badge)](https://discord.gg/qMu5Xn8Kaq)",
}


def repo_cell(full: str, count, url: str = None) -> str:
    stars_text = f" · ★ {count:,}" if count is not None else ""
    badge = f" {BADGES[full]}" if full in BADGES else ""
    return f"[{full}]({url or 'https://github.com/' + full}){stars_text}{badge}"


def section(prs: list) -> str:
    """The contributions body, without the date line. It is compared with the README to decide whether to write."""
    if not prs:
        return "No merged pull requests found yet."
    by_repo = defaultdict(list)
    star_counts = {}
    repo_urls = {}
    for pr in prs:
        repository = pr.get("repository") or {}
        repo_name = repository.get("nameWithOwner")
        if not repo_name:
            continue
        by_repo[repo_name].append(pr)
        star_counts[repo_name] = repository.get("stargazerCount")
        repo_urls[repo_name] = repository.get("url")
    if not by_repo:
        return "No merged pull requests found yet."
    repos = sorted(by_repo, key=lambda r: (-(star_counts[r] or 0), -len(by_repo[r]), r.lower()))
    top = ", ".join(repo_cell(r, star_counts[r], repo_urls.get(r)) for r in repos[:TOP])
    rows = []
    for r in repos:
        merged = sorted(by_repo[r], key=lambda p: p["closedAt"], reverse=True)
        numbers = ", ".join(f"[#{pr['number']}]({pr['url']})" for pr in merged)  # one row per repository
        rows.append(f"| {repo_cell(r, star_counts[r], repo_urls.get(r))} | {numbers} |")
    return "\n".join([
        f"**{len(prs)} merged pull requests** across **{len(repos)} repositories**. Most starred: {top}.",
        "",
        "<details>",
        f"<summary>Show all {len(repos)} repositories</summary>",
        "",
        "| Repository | Pull request |",
        "| --- | --- |",
        *rows,
        "",
        "</details>",
    ])


def block(body: str, stamp: str) -> str:
    return f"{START}\n{body}\n\n_Updated {stamp} (UTC) by a scheduled GitHub Action._\n{END}"


def current_body(text: str) -> str | None:
    """The body currently in the README, or None when the section has never been written."""
    m = re.search(re.escape(START) + r"\n(.*?)\n\n_Updated .*?_\n" + re.escape(END), text, re.S)
    return m.group(1) if m else None


def replace_section(text: str, body: str, stamp: str) -> str:
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if pattern.search(text):
        return pattern.sub(lambda _: block(body, stamp), text, count=1)
    return text.rstrip() + "\n\n" + block(body, stamp) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="Refresh the merged contributions list in README.md.")
    ap.add_argument("--print", action="store_true", help="print the section and leave README.md alone")
    args = ap.parse_args()
    body = section(merged_prs())
    if args.print:
        sys.stdout.reconfigure(encoding="utf-8")  # the star symbol is not in every console code page
        print(body)
        return
    text = README.read_text(encoding="utf-8")
    if current_body(text) == body:
        print("no change")  # no daily no-op commits: the history only shows real changes
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    README.write_text(replace_section(text, body, stamp), encoding="utf-8")
    print("updated README.md")


if __name__ == "__main__":
    main()
