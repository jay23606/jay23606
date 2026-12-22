#!/usr/bin/env python3
"""Rewrite this profile README's merged-contributions section with GitHub GraphQL.

The scheduled workflow runs daily. PR pages include repository star counts, avoiding
one separate API request per repository. Standard library only.
"""
from __future__ import annotations

import argparse
import html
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
        mergedAt
        additions
        deletions
        changedFiles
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
API_WINDOW_DAYS = 365
CHART_START = date(2026, 10, 12)  # profile repository creation date
README = Path(__file__).resolve().parent.parent / "README.md"
CHART = Path(__file__).resolve().parent.parent / "assets" / "contribution-activity.svg"
PR_CACHE = Path(__file__).resolve().parent.parent / "assets" / "contribution-prs.json"
INCREMENTAL_OVERLAP_DAYS = 7  # catch late indexing and recently updated PR metadata


def _is_rate_limit_error(message: str) -> bool:
    lowered = message.lower()
    return "rate limit" in lowered or "abuse detection" in lowered


def _is_transient_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in ("http 502", "http 503", "http 504", "bad gateway", "temporarily unavailable"))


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
        if (_is_rate_limit_error(detail) or _is_transient_error(detail)) and attempt < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[attempt]
            reason = "GitHub rate limit" if _is_rate_limit_error(detail) else "temporary GitHub error"
            print(f"{reason}; retrying in {delay}s.", file=sys.stderr)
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
      nodes { iid title webUrl mergedAt diffStatsSummary { additions deletions changes fileCount } project { fullPath visibility starCount } }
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
                "title": node.get("title", ""),
                "url": node["webUrl"],
                "closedAt": node["mergedAt"],
                "mergedAt": node["mergedAt"],
                "additions": (node.get("diffStatsSummary") or {}).get("additions"),
                "deletions": (node.get("diffStatsSummary") or {}).get("deletions"),
                "changedFiles": (node.get("diffStatsSummary") or {}).get("fileCount"),
                "repository": {
                    "nameWithOwner": project["fullPath"],
                    "stargazerCount": project.get("starCount"),
                    "url": f"https://gitlab.com/{project['fullPath']}",
                },
            })
        if not block["pageInfo"]["hasNextPage"]:
            return rows
        cursor = block["pageInfo"]["endCursor"]


def _pr_key(pr: dict) -> tuple[str, str]:
    return ((pr.get("repository") or {}).get("nameWithOwner", "").lower(), str(pr.get("number", "")))


def _deduplicate(prs: list[dict]) -> list[dict]:
    # Preserve upstream order for callers and existing display assumptions; the
    # README groups and sorts rows independently where chronological order matters.
    unique = {}
    for pr in prs:
        key = _pr_key(pr)
        if key != ("", ""):
            unique[key] = pr
    return list(unique.values())


def _read_pr_cache() -> list[dict] | None:
    if not PR_CACHE.exists():
        return None
    try:
        data = json.loads(PR_CACHE.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(pr, dict) for pr in data):
            raise ValueError("expected a JSON list of pull requests")
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Contribution cache is unreadable ({PR_CACHE}): {exc}") from exc


def _write_pr_cache(prs: list[dict]) -> bool:
    PR_CACHE.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(_deduplicate(prs), ensure_ascii=False, indent=2) + "\n"
    if PR_CACHE.exists() and PR_CACHE.read_text(encoding="utf-8") == content:
        return False
    PR_CACHE.write_text(content, encoding="utf-8")
    return True


def merged_prs(*, full_refresh: bool = False) -> list[dict]:
    """Use the checked-in PR cache and fetch only the recent overlap on normal runs."""
    cached = None if full_refresh else _read_pr_cache()
    if not cached:
        print("Building full contribution history." if full_refresh or cached == [] else
              "No contribution cache yet; building full history.")
        github = _github_merged_prs()
        combined = github + gitlab_merged()
    else:
        latest = max(merged_date(pr) for pr in cached)
        start = max(CHART_START, latest - timedelta(days=INCREMENTAL_OVERLAP_DAYS))
        today = datetime.now(timezone.utc).date()
        print(f"Refreshing contributions from {start.isoformat()} through {today.isoformat()}.")
        recent = _fetch_date_range(start, today) if start <= today else []
        combined = cached + recent + gitlab_merged()
    return _deduplicate(combined)


def _github_merged_prs() -> list[dict]:
    count, prs = _search_prs(SEARCH_QUERY)
    if count <= MAX_SEARCH_RESULTS:
        return prs
    # When the entire history fits in the trailing year, avoid probing every
    # calendar year. This is common for an actively updated profile README.
    today = datetime.now(timezone.utc).date()
    recent_start = today - timedelta(days=API_WINDOW_DAYS - 1)
    recent_count, _ = _search_prs(
        f"{SEARCH_QUERY} merged:{recent_start.isoformat()}..{today.isoformat()}"
    )
    if recent_count == count:
        return _fetch_date_range(recent_start, today)

    # Search is capped at 1,000 results. Year windows partition older history,
    # then dense windows split recursively until each one is complete.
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


def merged_date(pr: dict) -> date:
    value = pr.get("mergedAt") or pr.get("closedAt") or ""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).date()


def pr_link(pr: dict) -> str:
    additions = pr.get("additions")
    deletions = pr.get("deletions")
    files = pr.get("changedFiles")
    if additions is None or deletions is None:
        detail = "LOC stats unavailable"
    else:
        net = additions - deletions
        detail = f"+{additions:,} / -{deletions:,} LOC; net {net:+,}"
        if files is not None:
            detail += f"; {files} file{'s' if files != 1 else ''}"
    detail += f"; merged {merged_date(pr).isoformat()}"
    title = detail.replace('"', "&quot;").replace("\\", "\\\\")
    return f"[#{pr['number']}]({pr['url']} \"{title}\")"


def activity(prs: list[dict], today: date | None = None) -> list[dict]:
    today = today or datetime.now(timezone.utc).date()
    days = max(1, (today - CHART_START).days + 1)
    start = CHART_START
    rows = {start + timedelta(days=i): {"additions": 0, "deletions": 0, "prs": 0}
            for i in range(days)}
    for pr in prs:
        try:
            day = merged_date(pr)
        except (TypeError, ValueError):
            continue
        if day not in rows:
            continue
        rows[day]["prs"] += 1
        rows[day]["additions"] += pr.get("additions") or 0
        rows[day]["deletions"] += pr.get("deletions") or 0
    return [{"date": day, **values} for day, values in rows.items()]


def render_chart(prs: list[dict], today: date | None = None) -> str:
    """Render a dependency-free SVG of daily net LOC and merged PR volume since the profile repo began."""
    rows = activity(prs, today)
    days = len(rows)
    width, height = 960, 440
    left, right = 62, 20
    plot_w = width - left - right
    step = plot_w / days
    net_values = [r["additions"] - r["deletions"] for r in rows]
    nonzero = sorted(abs(v) for v in net_values if v)
    # A single very large PR otherwise flattens the other 364 days. The bar
    # height uses the 95th percentile; each bar's hover text keeps the real value.
    bound = max(1, nonzero[int(0.95 * (len(nonzero) - 1))] if nonzero else 1)
    top_y, top_h = 54, 220
    zero_y = top_y + top_h / 2
    scale = (top_h / 2 - 14) / bound
    count_max = max(1, max((r["prs"] for r in rows), default=1))
    lower_y, lower_h = 334, 72
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        '<title id="title">Daily merged contribution activity</title>',
        f'<desc id="desc">Daily net lines changed, with a 30-day average, and merged pull request count since {CHART_START.isoformat()}.</desc>',
        '<rect width="100%" height="100%" fill="#0d1117" rx="14"/>',
        '<g font-family="system-ui, sans-serif" fill="#c9d1d9">',
        f'<text x="24" y="30" font-size="16" font-weight="600">Daily net LOC change · since {CHART_START.isoformat()} · bars capped at 95th percentile</text>',
        f'<text x="{left-6}" y="{top_y+12}" text-anchor="end" font-size="10">+{bound:,}</text>',
        f'<text x="{left-6}" y="{zero_y+14:.1f}" text-anchor="end" font-size="10">-{bound:,}</text>',
        f'<line x1="{left}" y1="{zero_y:.1f}" x2="{width-right}" y2="{zero_y:.1f}" stroke="#6e7681" stroke-width="1"/>',
    ]
    for i, row in enumerate(rows):
        net = row["additions"] - row["deletions"]
        if net:
            x = left + i * step
            bar_h = max(1, min(abs(net), bound) * scale)
            y = zero_y - bar_h if net > 0 else zero_y
            color = "#3fb950" if net > 0 else "#f85149"
            label = f'{row["date"]}: +{row["additions"]:,} / -{row["deletions"]:,} LOC; net {net:+,}'
            parts.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{max(1, step):.2f}" height="{bar_h:.2f}" fill="{color}"><title>{html.escape(label)}</title></rect>')
    # Rolling net average smooths day-to-day variance without hiding the daily values.
    points = []
    for i in range(days):
        lo = max(0, i - 29)
        avg = max(-bound, min(bound, sum(net_values[lo:i+1]) / (i - lo + 1)))
        points.append(f"{left + i * step + step / 2:.2f},{zero_y - avg * scale:.2f}")
    parts.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="#58a6ff" stroke-width="2"/>')
    parts.extend([
        '<text x="24" y="309" font-size="16" font-weight="600">Merged pull requests per day</text>',
        f'<line x1="{left}" y1="{lower_y+lower_h}" x2="{width-right}" y2="{lower_y+lower_h}" stroke="#6e7681"/>',
    ])
    for i, row in enumerate(rows):
        if row["prs"]:
            x = left + i * step
            bar_h = row["prs"] / count_max * lower_h
            label = f'{row["date"]}: {row["prs"]} merged PR(s)'
            parts.append(f'<rect x="{x:.2f}" y="{lower_y+lower_h-bar_h:.2f}" width="{max(1, step):.2f}" height="{bar_h:.2f}" fill="#a371f7"><title>{html.escape(label)}</title></rect>')
    parts.extend([
        f'<text x="{left}" y="430" font-size="11">{rows[0]["date"].isoformat()}</text>',
        f'<text x="{width-right}" y="430" text-anchor="end" font-size="11">{rows[-1]["date"].isoformat()}</text>',
        '<rect x="690" y="12" width="10" height="10" fill="#3fb950"/><text x="704" y="21" font-size="11">positive net</text>',
        '<rect x="790" y="12" width="10" height="10" fill="#f85149"/><text x="804" y="21" font-size="11">negative net</text>',
        '<line x1="890" y1="17" x2="908" y2="17" stroke="#58a6ff" stroke-width="2"/><text x="912" y="21" font-size="11">30d avg</text>',
        '</g></svg>',
    ])
    return "\n".join(parts) + "\n"


def write_chart(prs: list[dict]) -> bool:
    CHART.parent.mkdir(parents=True, exist_ok=True)
    svg = render_chart(prs)
    if CHART.exists() and CHART.read_text(encoding="utf-8") == svg:
        return False
    CHART.write_text(svg, encoding="utf-8")
    return True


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
    today = datetime.now(timezone.utc).date()
    recent = [pr for pr in prs if 0 <= (today - merged_date(pr)).days < 30]
    recent_adds = sum(pr.get("additions") or 0 for pr in recent)
    recent_dels = sum(pr.get("deletions") or 0 for pr in recent)
    recent_files = sum(pr.get("changedFiles") or 0 for pr in recent)
    rows = []
    for r in repos:
        merged = sorted(by_repo[r], key=lambda p: p["closedAt"], reverse=True)
        numbers = ", ".join(pr_link(pr) for pr in merged)  # title tooltip exposes per-PR change volume
        rows.append(f"| {repo_cell(r, star_counts[r], repo_urls.get(r))} | {numbers} |")
    return "\n".join([
        f"**{len(prs)} merged pull requests** across **{len(repos)} repositories**. Most starred: {top}.",
        "",
        f"Last 30 days: **{len(recent)} merged PRs**, **+{recent_adds:,} / -{recent_dels:,} LOC** (net **{recent_adds-recent_dels:+,}**), **{recent_files:,} files changed**.",
        "",
        f"![Daily net LOC change and merged PR count since {CHART_START.isoformat()}](assets/contribution-activity.svg)",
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
    ap.add_argument("--full", action="store_true", help="ignore the cache and rebuild all contribution history")
    args = ap.parse_args()
    prs = merged_prs(full_refresh=args.full)
    body = section(prs)
    if args.print:
        sys.stdout.reconfigure(encoding="utf-8")  # the star symbol is not in every console code page
        print(body)
        return
    text = README.read_text(encoding="utf-8")
    cache_changed = _write_pr_cache(prs)
    chart_changed = write_chart(prs)
    if current_body(text) == body:
        print("updated contribution cache, chart, or both" if cache_changed or chart_changed else "no change")
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    README.write_text(replace_section(text, body, stamp), encoding="utf-8")
    print("updated README.md")


if __name__ == "__main__":
    main()
