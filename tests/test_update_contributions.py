import json
import subprocess
import unittest
from datetime import date
from unittest.mock import call, patch

from scripts import update_contributions as updater


def graphql_result(nodes, *, has_next=False, cursor=None, count=None):
    return subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=json.dumps({
            "data": {
                "search": {
                    "issueCount": len(nodes) if count is None else count,
                    "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    "nodes": nodes,
                }
            }
        }),
        stderr="",
    )


def pull_request(repo, number, stars, closed_at):
    return {
        "number": number,
        "title": f"Contribution {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "closedAt": closed_at,
        "mergedAt": closed_at,
        "additions": number * 10,
        "deletions": number * 2,
        "changedFiles": number,
        "repository": {"nameWithOwner": repo, "stargazerCount": stars},
    }


class MergedPullRequestTests(unittest.TestCase):
    @patch("scripts.update_contributions.subprocess.run")
    @patch("scripts.update_contributions._read_pr_cache", return_value=None)
    def test_fetches_prs_in_graphql_pages_with_star_counts_batched(self, read_cache, run):
        first = pull_request("example/one", 1, 10, "2026-01-01T00:00:00Z")
        second = pull_request("example/two", 2, 200, "2026-02-01T00:00:00Z")
        run.side_effect = [
            graphql_result([first], has_next=True, cursor="next-page", count=2),
            graphql_result([second], count=2),
        ]

        prs = updater.merged_prs()

        self.assertEqual([first, second], prs)
        self.assertEqual(2, run.call_count)
        first_args = run.call_args_list[0].args[0]
        second_args = run.call_args_list[1].args[0]
        self.assertEqual(["gh", "api", "graphql"], first_args[:3])
        self.assertIn("searchQuery=is:pr is:merged author:jay23606 -user:jay23606 -org:UltraSignup1",
                      first_args)
        self.assertIn("stargazerCount", first_args[4])
        self.assertNotIn("cursor=next-page", first_args)
        self.assertIn("cursor=next-page", second_args)
        self.assertTrue(all("repos/" not in arg for arg in first_args))

    @patch("scripts.update_contributions.subprocess.run")
    def test_splits_search_when_history_exceeds_github_result_cap(self, run):
        early = pull_request("example/early", 1, 10, "2010-01-01T00:00:00Z")
        late = pull_request("example/late", 2, 20, "2020-01-01T00:00:00Z")
        run.side_effect = [
            graphql_result([], count=1001, has_next=True, cursor="ignored"),
            graphql_result([early], count=1),
            graphql_result([late], count=1),
        ]

        prs = updater._fetch_date_range(date(2020, 1, 1), date(2020, 1, 2))

        self.assertEqual([early, late], prs)
        self.assertEqual(3, run.call_count)
        commands = [call_args.args[0] for call_args in run.call_args_list]
        queries = [command[6] for command in commands]
        self.assertTrue(all("merged:" in query for query in queries))
        self.assertIn("merged:2020-01-01..2020-01-01", queries[1])
        self.assertIn("merged:2020-01-02..2020-01-02", queries[2])

    @patch("scripts.update_contributions.time.sleep")
    @patch("scripts.update_contributions.subprocess.run")
    @patch("scripts.update_contributions._read_pr_cache", return_value=None)
    def test_retries_secondary_rate_limit_and_includes_star_counts_in_section(self, read_cache, run, sleep):
        rate_limited = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="",
            stderr="HTTP 403: You have exceeded a secondary rate limit.",
        )
        page = graphql_result([
            pull_request("example/low-stars", 1, 5, "2026-01-01T00:00:00Z"),
            pull_request("example/high-stars", 2, 50, "2026-02-01T00:00:00Z"),
        ])
        run.side_effect = [rate_limited, page]

        prs = updater.merged_prs()
        body = updater.section(prs)

        sleep.assert_called_once_with(30)
        self.assertIn("Most starred: [example/high-stars]", body)
        self.assertIn("★ 50", body)
        self.assertNotIn("★ 5 |", body.split("| Repository | Pull request |")[0])

    @patch("scripts.update_contributions.time.sleep")
    @patch("scripts.update_contributions.subprocess.run")
    @patch("scripts.update_contributions._read_pr_cache", return_value=None)
    def test_surfaces_rate_limit_after_bounded_retries(self, read_cache, run, sleep):
        failure = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="",
            stderr="HTTP 403: secondary rate limit.",
        )
        run.return_value = failure

        with self.assertRaisesRegex(RuntimeError, "secondary rate limit"):
            updater.merged_prs()

        self.assertEqual(4, run.call_count)
        self.assertEqual([call(30), call(60), call(120)], sleep.call_args_list)

    def test_groups_repositories_and_sorts_prs_newest_first(self):
        prs = [
            pull_request("example/repo", 1, 12, "2026-01-01T00:00:00Z"),
            pull_request("example/repo", 2, 12, "2026-02-01T00:00:00Z"),
        ]

        body = updater.section(prs)

        self.assertIn("**2 merged pull requests** across **1 repositories**", body)
        self.assertIn('[#2](https://github.com/example/repo/pull/2 "+20 / -4 LOC; net +16; 2 files; merged 2026-02-01")', body)
        self.assertIn('[#1](https://github.com/example/repo/pull/1 "+10 / -2 LOC; net +8; 1 file; merged 2026-01-01")', body)


if __name__ == "__main__":
    unittest.main()

