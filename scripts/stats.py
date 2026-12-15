#!/usr/bin/env python3
"""Zero-telemetry install & traffic tracker for aihub-chat.

Aggregates daily metrics from:
  1. npmmirror (domestic registry, including DeepSeek Harness China mirror)
  2. npmjs.org (global registry)
  3. GitHub Traffic API (clones, views, referrers, paths, stars, forks)
     with exact per-day GitHub Actions CI checkout subtraction.

Merges snapshots into data/stats/history.json so GitHub's 14-day rolling
traffic window is preserved permanently, exports data/stats/daily.csv,
and generates a standalone editorial HTML report at data/stats/dashboard.html.
"""
import argparse
import csv
import html
import json
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "ppxinyue/aihub"
DEFAULT_PACKAGE = "aihub-chat"
DEFAULT_SINCE = "2026-12-08"
DEFAULT_OUT = ROOT / "data" / "stats"


def http_json(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "aihub-stats/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gh_json(endpoint, accept=None):
    cmd = ["gh", "api", endpoint]
    if accept:
        cmd.extend(["-H", "Accept: " + accept])
    raw = subprocess.check_output(cmd, text=True, stderr=subprocess.PIPE, timeout=30)
    return json.loads(raw)


def fetch_npmmirror(package, start, end):
    data = http_json(f"https://registry.npmmirror.com/downloads/range/{start}:{end}/{package}")
    daily = {row["day"]: int(row.get("downloads") or 0) for row in data.get("downloads") or []}
    by_version = {}
    for ver, rows in (data.get("versions") or {}).items():
        by_version[ver] = {row["day"]: int(row.get("downloads") or 0) for row in rows or []}
    return {"daily": daily, "versions": by_version}


def fetch_npmjs(package, start, end):
    data = http_json(f"https://api.npmjs.org/downloads/range/{start}:{end}/{package}")
    daily = {row["day"]: int(row.get("downloads") or 0) for row in data.get("downloads") or []}
    versions_week = {}
    try:
        vdata = http_json(f"https://api.npmjs.org/versions/{package}/last-week")
        versions_week = {k: int(v) for k, v in (vdata.get("downloads") or {}).items()}
    except (urllib.error.URLError, ValueError, OSError):
        pass
    return {"daily": daily, "versions_last_week": versions_week}


def _log(msg, quiet=False):
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


def fetch_github(repo, ci_run_jobs_cache=None, quiet=False):
    cached = dict(ci_run_jobs_cache or {})
    endpoints = {
        "meta": (f"repos/{repo}", None),
        "clones": (f"repos/{repo}/traffic/clones", None),
        "views": (f"repos/{repo}/traffic/views", None),
        "paths": (f"repos/{repo}/traffic/popular/paths", None),
        "referrers": (f"repos/{repo}/traffic/popular/referrers", None),
        "stars": (f"repos/{repo}/stargazers?per_page=100", "application/vnd.github.star+json"),
        "runs": (f"repos/{repo}/actions/runs?per_page=100", None),
    }
    results = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {
            pool.submit(gh_json, ep, accept): key
            for key, (ep, accept) in endpoints.items()
        }
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()

    meta = results["meta"]
    clones = results["clones"]
    views = results["views"]
    paths = results["paths"]
    referrers = results["referrers"]
    stars_raw = results["stars"]
    runs_data = results["runs"]

    ci_runs_by_day = Counter()
    ci_jobs_by_day = Counter()
    to_fetch = []
    for run in runs_data.get("workflow_runs") or []:
        day = (run.get("created_at") or "")[:10]
        if not day:
            continue
        ci_runs_by_day[day] += 1
        rid = str(run["id"])
        if rid in cached and isinstance(cached[rid], dict) and "jobs" in cached[rid]:
            ci_jobs_by_day[day] += int(cached[rid]["jobs"])
        else:
            to_fetch.append((rid, day, run.get("status") == "completed"))

    if to_fetch:
        _log(f"  · 拉取 {len(to_fetch)} 次未缓存的 CI run 明细（并发中）...", quiet=quiet)
        def _fetch_jobs(rid):
            try:
                return len(gh_json(f"repos/{repo}/actions/runs/{rid}/jobs?per_page=100").get("jobs") or [])
            except (subprocess.SubprocessError, ValueError, OSError):
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                pool.submit(_fetch_jobs, rid): (rid, day, is_done)
                for rid, day, is_done in to_fetch
            }
            for fut in as_completed(futs):
                rid, day, is_done = futs[fut]
                cnt = fut.result()
                if cnt is not None:
                    ci_jobs_by_day[day] += cnt
                    if is_done:
                        cached[rid] = {"day": day, "jobs": cnt}

    owner = repo.split("/", 1)[0].lower()
    stargazers = [
        {
            "login": (item.get("user") or {}).get("login") or "",
            "starred_at": item.get("starred_at") or "",
            "external": ((item.get("user") or {}).get("login") or "").lower() != owner,
        }
        for item in stars_raw or []
    ]

    daily = {}
    for row in clones.get("clones") or []:
        day = row["timestamp"][:10]
        daily.setdefault(day, {})["gh_clones"] = int(row.get("count") or 0)
        daily[day]["gh_clone_uniques"] = int(row.get("uniques") or 0)
    for row in views.get("views") or []:
        day = row["timestamp"][:10]
        daily.setdefault(day, {})["gh_views"] = int(row.get("count") or 0)
        daily[day]["gh_view_uniques"] = int(row.get("uniques") or 0)
    for day, count in ci_jobs_by_day.items():
        daily.setdefault(day, {})["ci_jobs"] = count
        daily[day]["ci_runs"] = ci_runs_by_day.get(day, 0)

    return {
        "repo": repo,
        "stars": int(meta.get("stargazers_count") or 0),
        "external_stars": sum(1 for s in stargazers if s["external"]),
        "forks": int(meta.get("forks_count") or 0),
        "open_issues": int(meta.get("open_issues_count") or 0),
        "clones_14d_uniques": int(clones.get("uniques") or 0),
        "views_14d_uniques": int(views.get("uniques") or 0),
        "stargazers": stargazers,
        "popular_paths": paths or [],
        "referrers": referrers or [],
        "daily": daily,
        "ci_run_jobs": cached,
    }


def merge_history(history, npmmirror, npmjs, github, since=DEFAULT_SINCE):
    """Merge freshly fetched metrics into persisted history without losing aged-out 14-day GitHub rows."""
    merged = json.loads(json.dumps(history or {}))
    days = merged.setdefault("days", {})
    versions = merged.setdefault("npmmirror_versions", {})
    today = date.today().isoformat()

    for day, count in (npmmirror.get("daily") or {}).items():
        if since <= day <= today:
            days.setdefault(day, {})["npmmirror"] = int(count)
    for ver, vdays in (npmmirror.get("versions") or {}).items():
        target = versions.setdefault(ver, {})
        for day, count in vdays.items():
            if since <= day <= today:
                target[day] = int(count)

    for day, count in (npmjs.get("daily") or {}).items():
        if since <= day <= today:
            # Keep existing non-zero value if npmjs hasn't finalized today/yesterday yet.
            if int(count) > 0 or "npmjs" not in days.get(day, {}):
                days.setdefault(day, {})["npmjs"] = int(count)

    if npmjs.get("versions_last_week"):
        merged["npmjs_versions_last_week"] = npmjs["versions_last_week"]

    if github:
        for day, fields in (github.get("daily") or {}).items():
            if not (since <= day <= today):
                continue
            row = days.setdefault(day, {})
            for key in ("gh_clones", "gh_clone_uniques", "gh_views", "gh_view_uniques", "ci_jobs", "ci_runs"):
                if key in fields:
                    row[key] = int(fields[key])
        if github.get("ci_run_jobs"):
            merged.setdefault("ci_run_jobs", {}).update(github["ci_run_jobs"])
        merged["github_summary"] = {
            "repo": github.get("repo"),
            "stars": github.get("stars", 0),
            "external_stars": github.get("external_stars", 0),
            "forks": github.get("forks", 0),
            "open_issues": github.get("open_issues", 0),
            "clones_14d_uniques": github.get("clones_14d_uniques", 0),
            "views_14d_uniques": github.get("views_14d_uniques", 0),
            "stargazers": github.get("stargazers") or [],
            "popular_paths": github.get("popular_paths") or [],
            "referrers": github.get("referrers") or [],
        }

    # Drop any future placeholder dates from earlier runs
    for day in list(days):
        if day > today:
            del days[day]

    merged["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return merged


def summarize(history):
    """Compute denoised totals and daily rows from merged history."""
    days = history.get("days") or {}
    versions = history.get("npmmirror_versions") or {}
    gh = history.get("github_summary") or {}

    # Bot baseline calibration from 0.0.0-stage placeholder version (never installed by humans).
    stage_mirror_days = versions.get("0.0.0-stage") or {}
    stage_mirror_first = max(stage_mirror_days.values()) if stage_mirror_days else 7
    npmjs_ver = history.get("npmjs_versions_last_week") or {}
    stage_npmjs = int(npmjs_ver.get("0.0.0-stage") or 169)

    release_days = {}
    version_summary = []
    for ver in sorted(versions):
        vdays = versions[ver]
        total = sum(vdays.values())
        first_day = min(vdays) if vdays else ""
        if ver != "0.0.0-stage" and first_day:
            release_days.setdefault(first_day, []).append(ver)
        est_human = 0 if ver == "0.0.0-stage" else max(0, total - stage_mirror_first)
        version_summary.append({
            "version": ver,
            "first_day": first_day,
            "npmmirror_raw": total,
            "npmmirror_est_human": est_human,
            "daily": vdays,
        })

    rows = []
    tot_mirror = tot_npmjs = tot_gh_clones = tot_ci_jobs = tot_non_ci = tot_views = 0
    for day in sorted(days):
        d = days[day]
        nm = int(d.get("npmmirror") or 0)
        np_ = int(d.get("npmjs") or 0)
        gc = int(d.get("gh_clones") or 0)
        ci = int(d.get("ci_jobs") or 0)
        non_ci = max(0, gc - ci)
        gv = int(d.get("gh_views") or 0)
        gvu = int(d.get("gh_view_uniques") or 0)
        tot_mirror += nm
        tot_npmjs += np_
        tot_gh_clones += gc
        if "gh_clones" in d:
            tot_ci_jobs += ci
        tot_non_ci += non_ci
        tot_views += gv
        rows.append({
            "day": day,
            "npmmirror": nm,
            "npmjs": np_,
            "gh_clones": gc,
            "ci_jobs": ci,
            "gh_non_ci_clones": non_ci,
            "gh_clone_uniques": int(d.get("gh_clone_uniques") or 0),
            "gh_views": gv,
            "gh_view_uniques": gvu,
            "releases": ",".join(release_days.get(day) or []),
        })

    est_mirror_human = sum(v["npmmirror_est_human"] for v in version_summary)
    est_npmjs_human_upper = sum(
        max(0, int(cnt) - stage_npmjs) for ver, cnt in npmjs_ver.items() if ver != "0.0.0-stage"
    )

    return {
        "updated_at": history.get("updated_at") or "",
        "rows": rows,
        "versions": version_summary,
        "totals": {
            "npmmirror_raw": tot_mirror,
            "npmmirror_baseline_per_release": stage_mirror_first,
            "npmmirror_est_human": est_mirror_human,
            "npmjs_raw": tot_npmjs,
            "npmjs_baseline_per_release": stage_npmjs,
            "npmjs_est_human_upper": est_npmjs_human_upper,
            "gh_clones_raw": tot_gh_clones,
            "gh_ci_jobs": tot_ci_jobs,
            "gh_non_ci_clones": tot_non_ci,
            "gh_views": tot_views,
            "gh_view_uniques_14d": int(gh.get("views_14d_uniques") or 0),
            "stars": int(gh.get("stars") or 0),
            "external_stars": int(gh.get("external_stars") or 0),
            "forks": int(gh.get("forks") or 0),
        },
        "github": gh,
    }


def write_csv(path, rows):
    fields = [
        "day", "npmmirror", "npmjs", "gh_clones", "ci_jobs",
        "gh_non_ci_clones", "gh_clone_uniques", "gh_views", "gh_view_uniques", "releases",
    ]
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _svg_bar(width_pct, height_px, fill, hatched=False):
    pct = max(0.0, min(100.0, width_pct))
    w = max(2.0, pct * 1.48) if pct > 0 else 0.0
    rx = 1 if hatched else 2
    fill_attr = "url(#bh-hatch)" if hatched else fill
    rect = (
        f'<rect x="0" y="0" width="{w:.1f}" height="{height_px}" rx="{rx}" fill="{fill_attr}"/>'
        if w > 0
        else ""
    )
    return (
        f'<svg class="bar-svg" width="150" height="{height_px}" viewBox="0 0 150 {height_px}" '
        f'aria-hidden="true">{rect}</svg>'
    )


def render_html(summary, package, repo):
    t = summary["totals"]
    rows = summary["rows"]
    versions = summary["versions"]
    gh = summary["github"]

    max_ver_est = max([v["npmmirror_est_human"] for v in versions] or [1])
    max_ver_raw = max([v["npmmirror_raw"] for v in versions] or [1])
    max_day_m = max([r["npmmirror"] for r in rows] or [1])
    max_day_nonci = max([r["gh_non_ci_clones"] for r in rows] or [1])
    max_day_ci = max([r["ci_jobs"] for r in rows] or [1])
    ver_palette = ["#1b9d77", "#2c6fe0", "#5a3ec7", "#d9532f", "#e9a11b"]

    ver_trs = []
    for idx, v in enumerate(versions):
        is_stage = v["version"] == "0.0.0-stage"
        swatch_fill = "#8e949c" if is_stage else ver_palette[idx % len(ver_palette)]
        tag = "BASELINE" if is_stage else ("LATEST" if idx == len(versions) - 1 else "RELEASE")
        sub_meta = (
            f"npmmirror · 爬虫底噪标尺 · 首次出现 {v['first_day'] or '—'}"
            if is_stage
            else f"npmmirror + DSH 中国镜像 · 首次出现 {v['first_day'] or '—'}"
        )
        est_pct = (v["npmmirror_est_human"] / max(1, max_ver_est)) * 100.0
        raw_pct = (v["npmmirror_raw"] / max(1, max_ver_raw)) * 100.0
        if is_stage:
            est_cell = (
                f'<div class="metric-cell">{_svg_bar(raw_pct, 9, "#8e949c", hatched=True)}'
                f'<span class="val-muted">{v["npmmirror_raw"]}</span>'
                f'<span class="unit">底噪/版</span></div>'
            )
        else:
            est_cell = (
                f'<div class="metric-cell">{_svg_bar(est_pct, 18, swatch_fill)}'
                f'<span class="val-strong">~{v["npmmirror_est_human"]}</span>'
                f'<span class="unit">/{v["npmmirror_raw"]}</span></div>'
            )
        raw_cell = (
            f'<div class="metric-cell">{_svg_bar(raw_pct, 13, "#aab1bc")}'
            f'<span class="val-op">{v["npmmirror_raw"]}</span>'
            f'<span class="unit">dl</span></div>'
        )
        ver_trs.append(
            "<tr>"
            "<td><div class='entity'>"
            f"<span class='swatch' style='background:{swatch_fill}'></span>"
            f"<div><div class='ename'><code>{html.escape(v['version'])}</code>"
            f"<span class='etag'>{tag}</span></div>"
            f"<div class='emeta'>{html.escape(sub_meta)}</div></div>"
            "</div></td>"
            f"<td class='grp-start'>{est_cell}</td>"
            f"<td class='grp-start'>{raw_cell}</td>"
            "</tr>"
        )

    day_trs = []
    for r in rows:
        is_rel = bool(r["releases"])
        bar_color = "#2c6fe0" if is_rel else "#7aa5ec"
        m_pct = (r["npmmirror"] / max(1, max_day_m)) * 100.0
        nonci_pct = (r["gh_non_ci_clones"] / max(1, max_day_nonci)) * 100.0
        ci_pct = (r["ci_jobs"] / max(1, max_day_ci)) * 100.0
        rel_tag = f"<span class='etag'>{html.escape(r['releases'])}</span>" if is_rel else ""
        day_trs.append(
            "<tr>"
            "<td><div class='entity'>"
            f"<span class='swatch' style='background:{bar_color}'></span>"
            f"<div><div class='ename'>{html.escape(r['day'])}{rel_tag}</div>"
            f"<div class='emeta'>npmjs {r['npmjs']} · GH 浏览 {r['gh_views']} ({r['gh_view_uniques']} 独立)</div></div>"
            "</div></td>"
            f"<td class='grp-start'><div class='metric-cell'>{_svg_bar(m_pct, 18, bar_color)}"
            f"<span class='val-strong'>{r['npmmirror']}</span><span class='unit'>dl</span></div></td>"
            f"<td class='grp-start'><div class='metric-cell'>{_svg_bar(nonci_pct, 13, '#aab1bc')}"
            f"<span class='val-op'>{r['gh_non_ci_clones']}</span><span class='unit'>/{r['gh_clones']}</span></div></td>"
            f"<td class='grp-start'><div class='metric-cell'>{_svg_bar(ci_pct, 9, '#8e949c', hatched=True)}"
            f"<span class='val-muted'>{r['ci_jobs']}</span><span class='unit'>jobs</span></div></td>"
            "</tr>"
        )

    stars_html = ", ".join(
        f"{html.escape(s['login'])} ({html.escape(s['starred_at'][:10])})"
        + (" [外部]" if s.get("external") else " [作者]")
        for s in gh.get("stargazers") or []
    ) or "暂无"

    date_span = f"{rows[0]['day']} – {rows[-1]['day']}" if rows else "—"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(package)} · Install &amp; Traffic Ledger</title>
<style>
  :root {{
    --canvas: #f8f9fb;
    --ink: #18191d;
    --ink-2: #4b515c;
    --muted: #6f7580;
    --rule-strong: #1e1f24;
    --rule-mid: #c5c8cd;
    --rule-row: #d7d8dc;
    --rule-col: #dcdfe3;
    --serif: Georgia, "Source Serif 4", "Songti SC", "Noto Serif SC", serif;
    --sans: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", "Segoe UI", sans-serif;
    --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 36px 24px 64px;
    background: var(--canvas);
    color: var(--ink);
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
  }}
  .ledger {{
    max-width: 1120px;
    margin: 0 auto;
    border: 1px solid #d5d8dd;
    padding: 32px 36px 28px;
    background: var(--canvas);
  }}
  .masthead-top {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-family: var(--mono);
    font-size: 11px;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--muted);
    margin-bottom: 10px;
  }}
  h1 {{
    font-family: var(--serif);
    font-size: 30px;
    font-weight: 500;
    line-height: 1.2;
    margin: 0 0 8px;
    color: var(--ink);
    letter-spacing: -0.01em;
  }}
  .deck {{
    font-size: 13.5px;
    color: #5f6672;
    line-height: 1.5;
    margin: 0 0 18px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--rule-mid);
  }}
  .deck a {{ color: #2c6fe0; text-decoration: none; }}
  .summary-strip {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    border-bottom: 1px solid var(--rule-mid);
    margin-bottom: 28px;
  }}
  .stat-cell {{
    padding: 14px 18px 16px 0;
  }}
  .stat-cell + .stat-cell {{
    border-left: 1px solid var(--rule-col);
    padding-left: 18px;
  }}
  .stat-kicker {{
    font-family: var(--mono);
    font-size: 10.5px;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--muted);
  }}
  .stat-val {{
    font-size: 28px;
    font-weight: 600;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
    margin: 4px 0 3px;
    letter-spacing: -0.02em;
  }}
  .stat-sub {{
    font-size: 11.5px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }}
  .section-head {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin: 26px 0 8px;
  }}
  .section-head h2 {{
    font-family: var(--serif);
    font-size: 19px;
    font-weight: 500;
    margin: 0;
    color: var(--ink);
  }}
  .section-meta {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 10px;
  }}
  thead th {{
    font-family: var(--mono);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--ink-2);
    text-align: left;
    padding: 10px 14px 10px 0;
    border-top: 1px solid var(--rule-mid);
    border-bottom: 2px solid var(--rule-strong);
  }}
  tbody td {{
    height: 50px;
    padding: 8px 14px 8px 0;
    border-bottom: 1px solid var(--rule-row);
    vertical-align: middle;
  }}
  .grp-start {{
    border-left: 1px solid var(--rule-col);
    padding-left: 16px;
  }}
  .entity {{
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .swatch {{
    width: 11px;
    height: 11px;
    border-radius: 2px;
    flex: 0 0 11px;
  }}
  .ename {{
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
    display: flex;
    align-items: baseline;
    gap: 7px;
  }}
  .ename code {{
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 600;
    background: none;
    padding: 0;
  }}
  .etag {{
    font-family: var(--mono);
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--muted);
  }}
  .emeta {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
  }}
  .metric-cell {{
    display: flex;
    align-items: center;
    gap: 8px;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  .bar-svg {{
    flex: 0 0 150px;
    display: block;
  }}
  .val-strong {{
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink);
  }}
  .val-op {{
    font-size: 13px;
    font-weight: 500;
    color: var(--ink);
  }}
  .val-muted {{
    font-size: 12.5px;
    font-weight: 500;
    color: var(--muted);
  }}
  .unit {{
    font-family: var(--mono);
    font-size: 11px;
    color: #7c828d;
  }}
  .footer {{
    margin-top: 22px;
    padding-top: 14px;
    border-top: 1px solid var(--rule-mid);
    font-size: 11.5px;
    line-height: 1.6;
    color: #646a74;
  }}
  .footer p {{ margin: 0 0 5px; }}
  .footer code {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--ink-2);
  }}
</style>
</head>
<body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <defs>
    <pattern id="bh-hatch" width="6" height="6" patternTransform="rotate(45 0 0)" patternUnits="userSpaceOnUse">
      <rect width="6" height="6" fill="#f8f9fb"/>
      <line x1="0" y1="0" x2="0" y2="6" stroke="#8e949c" stroke-width="2.2"/>
    </pattern>
  </defs>
</svg>
<div class="ledger">
  <div class="masthead-top">
    <span>AIHUB TELEMETRY-FREE LEDGER · {html.escape(package)}</span>
    <span>Updated {html.escape(summary['updated_at'])}</span>
  </div>
  <h1>{html.escape(package)} 真实安装量与流量去噪台账</h1>
  <p class="deck">
    零上报离线聚合国内 <code>npmmirror</code>（含 DeepSeek Harness 中国大陆镜像源）、<code>npmjs.org</code> 与 GitHub Traffic API；以 <code>0.0.0-stage</code> 作发版爬虫底噪标尺并按日扣除 CI Job。
    来源：<a href="https://github.com/{html.escape(repo)}">github.com/{html.escape(repo)}</a>
  </p>

  <div class="summary-strip">
    <div class="stat-cell">
      <div class="stat-kicker">EST. HUMAN INSTALLS (CN)</div>
      <div class="stat-val">~{t['npmmirror_est_human']}</div>
      <div class="stat-sub">npmmirror 原始 {t['npmmirror_raw']} · 底噪 {t['npmmirror_baseline_per_release']}/版</div>
    </div>
    <div class="stat-cell">
      <div class="stat-kicker">EXTERNAL STARS</div>
      <div class="stat-val">{t['external_stars']}</div>
      <div class="stat-sub">总 Star {t['stars']} · Fork {t['forks']}</div>
    </div>
    <div class="stat-cell">
      <div class="stat-kicker">GH UNIQUE VISITORS (14D)</div>
      <div class="stat-val">{t['gh_view_uniques_14d']}</div>
      <div class="stat-sub">已归档总浏览 {t['gh_views']} 次</div>
    </div>
    <div class="stat-cell">
      <div class="stat-kicker">GH NON-CI CLONES</div>
      <div class="stat-val">{t['gh_non_ci_clones']}</div>
      <div class="stat-sub">总 {t['gh_clones_raw']} − CI {t['gh_ci_jobs']}（含公开仓库爬虫）</div>
    </div>
  </div>

  <div class="section-head">
    <h2>按版本去噪拆解（npmmirror · 含 DSH 插件镜像）</h2>
    <span class="section-meta">{len(versions)} versions · sorted by semver ascending · column-normalized bars</span>
  </div>
  <table>
    <thead>
      <tr>
        <th style="width:40%">VERSION / SCOPE</th>
        <th class="grp-start" style="width:32%">EST. HUMAN INSTALLS (PRIMARY / HATCHED BASELINE)</th>
        <th class="grp-start" style="width:28%">RAW NPMMIRROR DOWNLOADS</th>
      </tr>
    </thead>
    <tbody>{"".join(ver_trs)}</tbody>
  </table>

  <div class="section-head">
    <h2>每日趋势与 CI 扣除明细（已本地持久化）</h2>
    <span class="section-meta">{len(rows)} days shown ({html.escape(date_span)}) · sorted by date ascending</span>
  </div>
  <table>
    <thead>
      <tr>
        <th style="width:34%">DATE (UTC) / RELEASE</th>
        <th class="grp-start" style="width:24%">NPMMIRROR DAILY</th>
        <th class="grp-start" style="width:23%">GH NON-CI / RAW CLONES</th>
        <th class="grp-start" style="width:19%">CI JOBS (EXCLUDED)</th>
      </tr>
    </thead>
    <tbody>{"".join(day_trs)}</tbody>
  </table>

  <div class="footer">
    <p><strong>口径与归一化：</strong>各列横条均按该列当前展示的最大值独立归一化（主指标实色高条 18px，原始/资源指标灰蓝条 13px，底噪/扣除项斜纹条 9px）。</p>
    <p><strong>去噪说明：</strong><code>0.0.0-stage</code> 是 332 B 占位包，其首日下载量（npmmirror = {t['npmmirror_baseline_per_release']}，npmjs = {t['npmjs_baseline_per_release']}）用作每版自动抓取底噪标尺；npmjs 官方源扣除每版底噪后估算上限约 {t['npmjs_est_human_upper']} 次（统计延迟 1–2 天）。</p>
    <p><strong>GitHub Stargazers：</strong>{stars_html} · 本地台账已持久化至 <code>data/stats/history.json</code>，不受 GitHub Traffic API 14 天滚动过期限制。</p>
  </div>
</div>
</body>
</html>
"""


def print_report(summary, out_dir):
    t = summary["totals"]
    print(f"=== aihub-chat 统计汇总（更新于 {summary['updated_at']}）===")
    print(
        f"npmmirror（含 DSH 中国镜像）: 原始 {t['npmmirror_raw']} 次 | "
        f"扣除每版底噪({t['npmmirror_baseline_per_release']})估算真实安装 ≈ {t['npmmirror_est_human']} 次"
    )
    print(
        f"npmjs.org（全球官方源）     : 原始 {t['npmjs_raw']} 次 | "
        f"扣除全球镜像底噪({t['npmjs_baseline_per_release']}/版)上限 ≈ {t['npmjs_est_human_upper']} 次"
    )
    print(
        f"GitHub 仓库                : Stars {t['stars']}（外部 {t['external_stars']}）· Forks {t['forks']} · "
        f"14天独立访客 {t['gh_view_uniques_14d']} 人 · 非 CI Clone {t['gh_non_ci_clones']}（总 {t['gh_clones_raw']} − CI {t['gh_ci_jobs']}）"
    )
    print("\n按天明细：")
    print(f"{'Date':10s} | {'mirror':>6s} | {'npmjs':>5s} | {'GH_cln':>6s} | {'CI':>3s} | {'nonCI':>5s} | {'Views':>9s} | Release")
    print("-" * 72)
    for r in summary["rows"]:
        views_s = f"{r['gh_views']}({r['gh_view_uniques']}u)"
        print(
            f"{r['day']:10s} | {r['npmmirror']:6d} | {r['npmjs']:5d} | {r['gh_clones']:6d} | "
            f"{r['ci_jobs']:3d} | {r['gh_non_ci_clones']:5d} | {views_s:>9s} | {r['releases']}"
        )
    print(f"\n已归档至：{out_dir}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Aggregate denoised install & traffic stats for aihub-chat.")
    parser.add_argument("--package", default=DEFAULT_PACKAGE)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--since", default=DEFAULT_SINCE)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument("--no-github", action="store_true", help="Skip GitHub Traffic API calls")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    hist_path = out_dir / "history.json"
    history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.is_file() else {}

    end_day = (date.today() + timedelta(days=1)).isoformat()
    quiet = args.json
    _log(f"正在并发拉取 {args.package} 统计数据（npmmirror / npmjs" + ("" if args.no_github else " / GitHub") + "）...", quiet=quiet)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_mirror = pool.submit(fetch_npmmirror, args.package, args.since, end_day)
        f_npmjs = pool.submit(fetch_npmjs, args.package, args.since, end_day)
        f_github = (
            None
            if args.no_github
            else pool.submit(fetch_github, args.repo, history.get("ci_run_jobs"), quiet)
        )
        npmmirror = f_mirror.result()
        _log("  ✓ npmmirror 已就绪", quiet=quiet)
        npmjs = f_npmjs.result()
        _log("  ✓ npmjs.org 已就绪", quiet=quiet)
        github = None if f_github is None else f_github.result()
        if github is not None:
            _log("  ✓ GitHub Traffic & CI 已就绪", quiet=quiet)

    merged = merge_history(history, npmmirror, npmjs, github, since=args.since)
    summary = summarize(merged)

    hist_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_csv(out_dir / "daily.csv", summary["rows"])
    (out_dir / "dashboard.html").write_text(render_html(summary, args.package, args.repo), encoding="utf-8")

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_report(summary, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
