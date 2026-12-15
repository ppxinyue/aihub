import csv
import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_stats_module():
    spec = importlib.util.spec_from_file_location("aihub_stats_script", ROOT / "scripts" / "stats.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StatsScriptTests(unittest.TestCase):
    def test_merge_preserves_older_github_days_and_denoises_metrics(self):
        stats = load_stats_module()
        old_history = {
            "days": {
                "2026-12-08": {
                    "npmmirror": 13,
                    "npmjs": 303,
                    "gh_clones": 72,
                    "ci_jobs": 14,
                    "gh_views": 26,
                    "gh_view_uniques": 2,
                }
            },
            "npmmirror_versions": {"0.0.0-stage": {"2026-12-08": 7}},
        }
        npmmirror = {
            "daily": {"2026-12-08": 13, "2026-12-10": 22},
            "versions": {
                "0.0.0-stage": {"2026-12-08": 7},
                "1.2.0": {"2026-12-10": 19, "2026-12-11": 2},
            },
        }
        npmjs = {
            "daily": {"2026-12-08": 303, "2026-12-10": 159},
            "versions_last_week": {"0.0.0-stage": 169, "1.2.0": 151},
        }
        # Simulate GitHub's 14-day window no longer returning 2026-12-08
        github = {
            "repo": "ppxinyue/aihub",
            "stars": 2,
            "external_stars": 1,
            "forks": 0,
            "open_issues": 0,
            "clones_14d_uniques": 30,
            "views_14d_uniques": 4,
            "stargazers": [
                {"login": "ppxinyue", "starred_at": "2026-12-11T05:06:15Z", "external": False},
                {"login": "leoxxd", "starred_at": "2026-12-14T10:58:59Z", "external": True},
            ],
            "popular_paths": [],
            "referrers": [],
            "daily": {
                "2026-12-10": {"gh_clones": 68, "gh_clone_uniques": 30, "gh_views": 5, "gh_view_uniques": 2, "ci_jobs": 14},
            },
        }

        merged = stats.merge_history(old_history, npmmirror, npmjs, github, since="2026-12-08")
        # Aged-out 2026-12-08 GitHub numbers must remain preserved!
        self.assertEqual(merged["days"]["2026-12-08"]["gh_clones"], 72)
        self.assertEqual(merged["days"]["2026-12-10"]["gh_clones"], 68)

        summary = stats.summarize(merged)
        totals = summary["totals"]
        self.assertEqual(totals["npmmirror_baseline_per_release"], 7)
        # 1.2.0 has 21 raw mirror downloads minus 7 baseline = 14 estimated human downloads
        self.assertEqual(totals["npmmirror_est_human"], 14)
        self.assertEqual(totals["gh_clones_raw"], 140)
        self.assertEqual(totals["gh_ci_jobs"], 28)
        self.assertEqual(totals["gh_non_ci_clones"], 112)
        self.assertEqual(totals["external_stars"], 1)

        with tempfile.TemporaryDirectory(prefix="aihub stats ") as tmp:
            csv_path = Path(tmp) / "daily.csv"
            stats.write_csv(csv_path, summary["rows"])
            with open(csv_path, encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([r["day"] for r in rows], ["2026-12-08", "2026-12-10"])
            self.assertEqual(rows[1]["gh_non_ci_clones"], "54")
            html_out = stats.render_html(summary, "aihub-chat", "ppxinyue/aihub")
            self.assertIn("aihub-chat", html_out)
            self.assertIn("leoxxd", html_out)

    def test_merge_handles_no_github_and_caches_ci_run_jobs(self):
        stats = load_stats_module()
        initial = {
            "days": {"2026-12-08": {"gh_clones": 72, "ci_jobs": 14}},
            "github_summary": {"repo": "ppxinyue/aihub", "stars": 2, "external_stars": 1},
            "ci_run_jobs": {"100": {"day": "2026-12-08", "jobs": 7}},
        }
        merged = stats.merge_history(
            initial,
            {"daily": {"2026-12-08": 13}, "versions": {}},
            {"daily": {"2026-12-08": 303}, "versions_last_week": {}},
            None,
            since="2026-12-08",
        )
        self.assertEqual(merged["github_summary"]["stars"], 2)
        self.assertEqual(merged["ci_run_jobs"]["100"]["jobs"], 7)
