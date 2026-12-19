"""Git/VCS activity collector for ASF projects.

Collects per-project commit and contribution metrics over a 12-month window.
Supports multiple backends:
  - github: Uses GitHub API (zero-checkout, API-only)
  - svn: Uses svn log against ASF's Subversion repository

Backend selection:
  1. Per-project override in config.yml:
       project_overrides:
         httpd:
           vcs: svn
           svn_path: https://svn.apache.org/repos/asf/httpd/httpd/trunk
  2. Default backend from config (data_sources.git.backend, default: github)

Metrics collected (monthly time series):
  - commits: number of commits
  - committers: unique committer count
  - For GitHub additionally:
    - prs_opened: PRs opened
    - prs_merged: PRs merged
    - prs_closed: PRs closed without merge

Also kept for the community metrics (see asfmetrics/community.py):
  - author_commits: commits per author per month
  - prs: one small record per pull request (created, merged, closed, draft)

Caching:
  - Past months are immutable. Once a month ends, git history for that month
    cannot change. We cache per-project monthly data and only re-fetch the
    current (in-progress) month.
  - Cache stored in: <json_dir>/_cache/git/<project>.json
  - --force-refresh clears all caches.
"""

import json
import subprocess
import time
from collections import defaultdict
from datetime import UTC, datetime

import httpx

from asfmetrics.collectors.github_repos import resolve_github_token, GITHUB_API
from asfmetrics.collectors import cache as CACHE
from asfmetrics import community
from asfmetrics.bots import bot_config, is_bot
from asfmetrics.config import get_cache_dir, get_json_dir, PROJECT_MAP_FILE


ASF_SVN_BASE = "https://svn.apache.org/repos/asf"

_COLLECTOR_NAME = "git"

# Bump when the cache layout gains data that old months cannot supply.
# A cache older than this is rebuilt with one full 12-month fetch.
#   2: author_commits per month, per-PR records in "prs"
#   3: PR records carry "b": 1 when a bot opened the pull request
#   4: PR records carry first-review data and bounded review coverage
SCHEMA_VERSION = 4

# ---------------------------------------------------------------------------
# GitHub API rate-limit tracking
# ---------------------------------------------------------------------------

# Threshold: if remaining calls drops below this, pause and wait for reset
RATE_LIMIT_FLOOR = 50

# Pagination caps (pages of 100 items) per repo per run. Configurable via
# data_sources.git.max_commit_pages / max_pr_pages; 0 or None = unlimited.
# When a cap is hit the result is flagged as truncated rather than silently
# undercounting.
DEFAULT_MAX_COMMIT_PAGES = 50
DEFAULT_MAX_PR_PAGES = 30
DEFAULT_MAX_REVIEW_PRS = 100
DEFAULT_MAX_CLOSURE_PRS = 25
PER_PAGE = 100

# Global state for rate limit tracking
_rate_limit = {
    "limit": None,       # Total budget (e.g. 5000)
    "remaining": None,   # Calls left
    "reset_at": None,    # Unix timestamp when budget resets
    "used": 0,           # Calls used this session
}


def _update_rate_limit(resp: httpx.Response) -> None:
    """Update rate limit state from GitHub response headers."""
    limit = resp.headers.get("x-ratelimit-limit")
    remaining = resp.headers.get("x-ratelimit-remaining")
    reset_at = resp.headers.get("x-ratelimit-reset")

    if remaining is not None:
        _rate_limit["remaining"] = int(remaining)
    if limit is not None:
        _rate_limit["limit"] = int(limit)
    if reset_at is not None:
        _rate_limit["reset_at"] = int(reset_at)
    _rate_limit["used"] += 1


def _check_rate_limit() -> None:
    """Check if we're approaching the rate limit. If so, wait for reset.

    Prints a loud warning and sleeps until the reset window.
    """
    remaining = _rate_limit["remaining"]
    if remaining is None:
        return  # Haven't made a request yet

    if remaining <= RATE_LIMIT_FLOOR:
        reset_at = _rate_limit["reset_at"]
        if reset_at:
            now = int(time.time())
            wait_seconds = max(reset_at - now + 5, 0)  # +5s buffer
            reset_time = datetime.fromtimestamp(reset_at, tz=UTC).astimezone().strftime("%H:%M:%S")
            print(f"\n{'='*60}")
            print("  ⚠️  GITHUB API RATE LIMIT WARNING")
            print(f"  Remaining: {remaining}/{_rate_limit['limit']}")
            print(f"  Used this session: {_rate_limit['used']}")
            print(f"  Resets at: {reset_time} ({wait_seconds}s from now)")
            print("  PAUSING until reset...")
            print(f"{'='*60}\n")
            if wait_seconds > 0:
                time.sleep(wait_seconds)
            # After sleeping, optimistically reset our counter
            _rate_limit["remaining"] = _rate_limit["limit"]
            print("  ✓ Rate limit reset. Resuming.\n")
        else:
            print(f"\n  ⚠️  Rate limit low ({remaining} remaining) but no reset time known. Continuing cautiously.\n")


def get_rate_limit_status() -> dict:
    """Return current rate limit status (for external callers / CLI)."""
    return dict(_rate_limit)


# Default paths in ASF SVN for common projects
# Projects can override with project_overrides in config
SVN_PATH_CONVENTIONS = {
    "httpd": f"{ASF_SVN_BASE}/httpd/httpd/trunk",
    "subversion": f"{ASF_SVN_BASE}/subversion/trunk",
    "apr": f"{ASF_SVN_BASE}/apr/apr/trunk",
}






def _month_key(dt: datetime) -> str:
    """Format a datetime as YYYY-MM."""
    return dt.strftime("%Y-%m")


def _first_of_month(month_str: str) -> datetime:
    """Parse YYYY-MM into a datetime at the 1st of that month."""
    return datetime.strptime(month_str + "-01", "%Y-%m-%d").replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Cache management
# ---------------------------------------------------------------------------





def _refresh_since(fetched_at: str) -> datetime:
    """Return where an incremental refresh should start fetching.

    Monthly data is overwritten a whole month at a time, so the refresh must
    start at the first day of the month of the last fetch. Starting at the
    fetch date itself would replace that month with only its later days.
    """
    fetched = datetime.strptime(fetched_at, "%Y-%m-%d").replace(tzinfo=UTC)
    return fetched.replace(day=1)


def _cache_usable(cache: dict | None) -> bool:
    """True if the cache has the current layout."""
    return bool(cache) and cache.get("_schema", 1) >= SCHEMA_VERSION


def invalidate_git_cache(config: dict) -> None:
    """Remove all git activity cache files."""
    CACHE.invalidate(config, _COLLECTOR_NAME)



# ---------------------------------------------------------------------------
# GitHub backend
# ---------------------------------------------------------------------------

def _github_headers(token: str | None) -> dict:
    """Build GitHub API request headers."""
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _fetch_github_commits(
    org: str,
    repo: str,
    since: datetime,
    token: str | None = None,
    max_pages: int | None = DEFAULT_MAX_COMMIT_PAGES,
    errors: list[str] | None = None,
) -> tuple[list[dict], bool]:
    """Fetch commit activity for a repo from GitHub API.

    Returns (commits, truncated): commits is a list of
    {date, author, login, name, email} dicts;
    truncated is True if max_pages was reached while more data remained.
    If ``errors`` is given, a failed request appends a message to it.
    """
    headers = _github_headers(token)
    commits = []
    page = 1
    since_str = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    truncated = False

    while True:
        url = f"{GITHUB_API}/repos/{org}/{repo}/commits"
        params = {"since": since_str, "per_page": PER_PAGE, "page": page}
        _check_rate_limit()

        try:
            resp = httpx.get(url, headers=headers, params=params, timeout=30)
            if resp.status_code == 409:
                # Empty repository
                break
            resp.raise_for_status()
            _update_rate_limit(resp)
            batch = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            if errors is not None:
                errors.append(f"{org}/{repo} commits page {page}: {e}")
            break

        if not batch:
            break

        for c in batch:
            commit_date = None
            if c.get("commit", {}).get("author", {}).get("date"):
                try:
                    commit_date = datetime.fromisoformat(
                        c["commit"]["author"]["date"].replace("Z", "+00:00")
                    )
                except (ValueError, TypeError):
                    pass

            login = (c.get("author") or {}).get("login")
            git_author = (c.get("commit") or {}).get("author", {}) or {}
            name = git_author.get("name")
            author = login or name or "unknown"

            if commit_date:
                commits.append({
                    "date": commit_date,
                    "author": author,
                    "login": login,
                    "name": name,
                    "email": git_author.get("email"),
                })

        if len(batch) < PER_PAGE:
            break  # last page

        if max_pages and page >= max_pages:
            truncated = True
            break

        page += 1

    return commits, truncated


def _fetch_github_prs(
    org: str,
    repo: str,
    since: datetime,
    token: str | None = None,
    max_pages: int | None = DEFAULT_MAX_PR_PAGES,
    errors: list[str] | None = None,
) -> tuple[list[dict], bool]:
    """Fetch pull requests for a repo from the GitHub API.

    Two passes, so a PR whose state changed after we last looked is seen again:
      1. Every PR that is open now, of any age. This is the backlog.
      2. Closed PRs, most recently updated first, until one is older than
         ``since``.
    A PR that shows up in both passes is kept once.

    Returns (prs, truncated): prs is a list of
    {number, created_at, merged_at, closed_at, updated_at, state, draft, author}
    dicts; truncated is True if max_pages was reached while more data remained.
    If ``errors`` is given, a failed request appends a message to it.
    """
    headers = _github_headers(token)
    since_str = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict = {}
    truncated = False

    passes = (
        ("open", {"state": "open", "sort": "created", "direction": "desc"}, False),
        ("closed", {"state": "closed", "sort": "updated", "direction": "desc"}, True),
    )
    for label, query, stop_at_since in passes:
        page = 1
        while True:
            url = f"{GITHUB_API}/repos/{org}/{repo}/pulls"
            params = {**query, "per_page": PER_PAGE, "page": page}
            _check_rate_limit()

            try:
                resp = httpx.get(url, headers=headers, params=params, timeout=30)
                resp.raise_for_status()
                _update_rate_limit(resp)
                batch = resp.json()
            except (httpx.HTTPError, ValueError) as e:
                if errors is not None:
                    errors.append(f"{org}/{repo} {label} PRs page {page}: {e}")
                break

            if not batch:
                break

            all_too_old = True
            for pr in batch:
                updated = pr.get("updated_at") or pr.get("created_at", "")
                if stop_at_since and updated < since_str:
                    continue
                all_too_old = False
                number = pr.get("number")
                if number is None:
                    number = f"{label}-{page}-{len(found)}"
                found[number] = {
                    "number": number,
                    "created_at": pr.get("created_at", ""),
                    "merged_at": pr.get("merged_at"),
                    "closed_at": pr.get("closed_at"),
                    "updated_at": updated,
                    "state": pr.get("state"),
                    "draft": bool(pr.get("draft")),
                    "author": (pr.get("user") or {}).get("login"),
                }

            if (stop_at_since and all_too_old) or len(batch) < PER_PAGE:
                break

            if max_pages and page >= max_pages:
                truncated = True
                break

            page += 1

    return list(found.values()), truncated


def _collect_closures(org: str, repo: str, records: dict, token: str | None, config: dict) -> None:
    """Backfill closed, unmerged PRs. The pulls list has no closed_by field."""
    limit = int(config.get("data_sources", {}).get("git", {}).get("max_closure_prs", DEFAULT_MAX_CLOSURE_PRS))
    if limit <= 0:
        return
    cutoff = CACHE.twelve_months_ago_str()
    extra, allow = bot_config(config)
    pending = [
        (rec["x"], number) for number, rec in records.items()
        if rec.get("x", "") >= cutoff and not rec.get("m") and not rec.get("d") and "s" not in rec
    ]
    for closed, number in sorted(pending, reverse=True)[:limit]:
        _check_rate_limit()
        try:
            resp = httpx.get(f"{GITHUB_API}/repos/{org}/{repo}/issues/{number}",
                             headers=_github_headers(token), timeout=30)
            resp.raise_for_status()
            _update_rate_limit(resp)
            issue = resp.json()
        except (httpx.HTTPError, ValueError):
            continue  # Leave unknown so the next run can retry.
        actor = (issue.get("closed_by") or {}).get("login")
        if not actor or issue.get("closed_at") != closed:
            continue  # The PR could have reopened since the list was fetched.
        # Generic automation closes PRs for other reasons too.
        stale = any(label["name"].lower() == "stale" for label in issue.get("labels", []))
        records[number]["s"] = int(
            is_bot(actor, extra=extra, allow=allow) and (actor.lower() == "stale[bot]" or stale)
        )


def _fetch_first_review(
    org: str,
    repo: str,
    number: int,
    author: str | None,
    token: str | None = None,
    bots: tuple[frozenset[str], frozenset[str]] = (frozenset(), frozenset()),
) -> tuple[str | None, bool] | None:
    """Find the first submitted review by a person other than the PR author.

    Approvals, change requests and comment-only reviews all count. Reviews by
    bot accounts do not.

    Returns (submitted_at, complete), or None if the request failed.
    ``complete`` is False when no review was found but more may exist past the
    first page.
    """
    url = f"{GITHUB_API}/repos/{org}/{repo}/pulls/{number}/reviews"
    _check_rate_limit()
    try:
        resp = httpx.get(url, headers=_github_headers(token), params={"per_page": 100}, timeout=30)
        resp.raise_for_status()
        _update_rate_limit(resp)
        reviews = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    extra_bots, allow_bots = bots
    submitted = []
    for review in reviews:
        login = (review.get("user") or {}).get("login")
        if (review.get("submitted_at") and review.get("state") != "PENDING"
                and login and login != author
                and not is_bot(login, extra=extra_bots, allow=allow_bots)):
            submitted.append(review["submitted_at"])
    return (min(submitted), True) if submitted else (None, len(reviews) < 100)


def _aggregate_github_monthly(
    repos: list[str],
    org: str,
    since: datetime,
    token: str | None,
    project: str = "",
    progress: str = "",
    max_commit_pages: int | None = DEFAULT_MAX_COMMIT_PAGES,
    max_pr_pages: int | None = DEFAULT_MAX_PR_PAGES,
    max_review_prs: int = 0,
    bots: tuple[frozenset[str], frozenset[str]] = (frozenset(), frozenset()),
    errors: list[str] | None = None,
    pr_store: dict | None = None,
    known_prs: dict | None = None,
) -> tuple[dict, dict]:
    """Fetch GitHub data per-repo into monthly buckets.

    If ``errors`` is given, each failed request appends a message to it, so
    the caller can avoid caching an incomplete result as fresh.

    If ``pr_store`` is given, it is filled with one record per pull request:
    {repo_name: {number: {"c": created, "m": merged, "x": closed, "d": 1, "b": 1}}}.
    "b" marks a pull request opened by a bot. "r" is its first review timestamp,
    "v" marks review history that was checked, and "u" is the PR's updated time
    at the last review lookup: until that changes, it is not looked up again.
    Pull request counts are worked out from these records when the result is
    built, so they stay right when a PR changes state in a later month.

    Returns (per_repo, truncated):
      per_repo: {repo_name: {month_str: {commits, committers, committer_list,
                 author_commits, bot_commits}}}
        Bot commits are kept apart: commits/committers are people only and
        bot_commits counts the rest. The result adds them back into the
        commit totals, because they are real commits.
      truncated: {repo_name: ["commits"|"prs", ...]} for repos where a pagination cap was hit
    """
    per_repo = {}
    truncated = {}

    total_repos = len(repos)
    for repo_idx, repo in enumerate(repos, 1):
        import sys
        sys.stdout.write(f"\r\033[K  {progress}{project}: [{repo_idx}/{total_repos}] {org}/{repo} — fetching commits...")
        sys.stdout.flush()

        monthly_commits = defaultdict(int)
        monthly_committers = defaultdict(set)
        monthly_author_commits = defaultdict(lambda: defaultdict(int))
        monthly_bot_commits = defaultdict(int)
        extra_bots, allow_bots = bots

        # Commits
        commits, commits_truncated = _fetch_github_commits(
            org, repo, since, token, max_pages=max_commit_pages, errors=errors
        )
        for c in commits:
            month = _month_key(c["date"])
            if is_bot(c.get("login"), c.get("name"), c.get("email"), extra_bots, allow_bots):
                monthly_bot_commits[month] += 1
                continue
            monthly_commits[month] += 1
            monthly_committers[month].add(c["author"])
            monthly_author_commits[month][c["author"]] += 1

        sys.stdout.write(f"\r\033[K  {progress}{project}: [{repo_idx}/{total_repos}] {org}/{repo} — {len(commits)} commits, fetching PRs...")
        sys.stdout.flush()

        # PRs
        prs, prs_truncated = _fetch_github_prs(
            org, repo, since, token, max_pages=max_pr_pages, errors=errors
        )
        hit = [k for k, v in (("commits", commits_truncated), ("prs", prs_truncated)) if v]
        if hit:
            truncated[repo] = hit
            sys.stdout.write(
                f"\n    warning: {org}/{repo}: pagination cap reached for "
                f"{', '.join(hit)} — counts are incomplete "
                f"(raise data_sources.git.max_commit_pages / max_pr_pages)\n"
            )
            sys.stdout.flush()
        if pr_store is not None and prs:
            records = pr_store.setdefault(repo, {})
            known = (known_prs or {}).get(repo, {})
            review_calls = 0
            for pr in sorted(prs, key=lambda p: p.get("updated_at") or p["created_at"], reverse=True):
                rec = {"c": pr["created_at"]}
                if pr.get("merged_at"):
                    rec["m"] = pr["merged_at"]
                if pr.get("state") == "closed":
                    rec["x"] = pr.get("closed_at") or pr["created_at"]
                if pr.get("draft"):
                    # Still a draft when fetched. Merged PRs are never drafts.
                    rec["d"] = 1
                else:
                    prior = known.get(str(pr["number"]), {})
                    # "s" records a stale-bot closure (1) or another closer (0).
                    if "s" in prior and prior.get("x") == rec.get("x") and "x" in rec and "m" not in rec:
                        rec["s"] = prior["s"]
                    first_review = prior.get("r")
                    checked = bool(first_review or prior.get("v"))
                    looked_up = prior.get("u")
                    updated = pr.get("updated_at")
                    unchanged = bool(updated) and looked_up == updated
                    if not first_review and not unchanged and review_calls < max_review_prs:
                        review_calls += 1
                        result = _fetch_first_review(
                            org, repo, pr["number"], pr.get("author"), token, bots
                        )
                        if result is not None:
                            first_review, checked = result
                            looked_up = updated
                    if first_review:
                        rec["r"] = first_review
                    elif looked_up:
                        rec["u"] = looked_up
                    if checked:
                        rec["v"] = 1
                if is_bot(pr.get("author"), None, None, extra_bots, allow_bots):
                    rec["b"] = 1
                records[str(pr["number"])] = rec

        all_months = sorted(
            set(monthly_commits.keys()) | set(monthly_bot_commits.keys())
        )

        if all_months:
            repo_data = {}
            for month in all_months:
                repo_data[month] = {
                    "commits": monthly_commits[month],
                    "committers": len(monthly_committers[month]),
                    "committer_list": sorted(monthly_committers[month]),
                    "author_commits": dict(sorted(monthly_author_commits[month].items())),
                    "bot_commits": monthly_bot_commits[month],
                }
            per_repo[repo] = repo_data

        rl_remaining = _rate_limit["remaining"]
        rl_info = f" [API: {rl_remaining}]" if rl_remaining is not None else ""
        sys.stdout.write(f"\r\033[K  {progress}{project}: [{repo_idx}/{total_repos}] {org}/{repo} ✓ {len(commits)} commits, {len(prs)} PRs{rl_info}")
        sys.stdout.flush()

    return per_repo, truncated


def _page_caps(config: dict) -> tuple[int | None, int | None]:
    """Read pagination caps from config (0/None = unlimited)."""
    git_config = config.get("data_sources", {}).get("git", {})
    return (
        git_config.get("max_commit_pages", DEFAULT_MAX_COMMIT_PAGES),
        git_config.get("max_pr_pages", DEFAULT_MAX_PR_PAGES),
    )


def _review_cap(config: dict) -> int:
    """Maximum PR review-history requests per repository; zero disables reviews."""
    return max(0, int(config.get("data_sources", {}).get("git", {}).get(
        "max_review_prs", DEFAULT_MAX_REVIEW_PRS
    )))



def collect_github_activity(
    project: str,
    repos: list[str],
    org: str,
    token: str | None,
    config: dict,
    progress: str = "",
) -> dict:
    """Collect Git activity metrics per-repo for a project via GitHub API, with caching.

    Output format: list of repos each with their own monthly time-series
    (mirrors mailing list structure for the frontend).
    """
    if not repos:
        return _build_result_from_cache(project, "github", {}, org=org, repos=repos)

    cache = CACHE.load_cache(project, config, _COLLECTOR_NAME)
    usable = _cache_usable(cache) and "repos_data" in cache

    if usable and CACHE.cache_is_current(cache):
        return _build_result_from_cache(project, "github", cache, org=org, repos=repos)

    if usable and cache.get("repos_data"):
        # Stale cache: re-fetch from the start of the month of the last fetch.
        # Months are overwritten whole, so a partial month must not be fetched.
        fetched_at = cache.get("_fetched_at", "")
        since = _refresh_since(fetched_at) if fetched_at else CACHE.twelve_months_ago()
        max_c, max_p = _page_caps(config)
        errors: list[str] = []
        fresh_prs: dict = {}
        fresh, fresh_truncated = _aggregate_github_monthly(
            repos, org, since, token, project=project, progress=progress,
            max_commit_pages=max_c, max_pr_pages=max_p, max_review_prs=_review_cap(config),
            bots=bot_config(config),
            errors=errors, pr_store=fresh_prs, known_prs=cache.get("prs", {}),
        )

        cached_repos = cache.get("repos_data", {})
        for repo_name, fresh_months in fresh.items():
            if repo_name not in cached_repos:
                cached_repos[repo_name] = {}
            for month_key, month_data in fresh_months.items():
                cached_repos[repo_name][month_key] = month_data

        cache["repos_data"] = cached_repos
        # PR records are replaced one by one: a PR seen again has its new state.
        stored_prs = cache.setdefault("prs", {})
        for repo_name, records in fresh_prs.items():
            stored_prs.setdefault(repo_name, {}).update(records)
        for repo_name in repos:
            _collect_closures(org, repo_name, stored_prs.get(repo_name, {}), token, config)
        # Truncation reflects the latest fetch: a repo that was capped before
        # stays flagged until an uncapped fetch covers it.
        prev_truncated = cache.get("_truncated", {})
        for repo_name in fresh:
            if repo_name not in fresh_truncated:
                prev_truncated.pop(repo_name, None)
        prev_truncated.update(fresh_truncated)
        cache["_truncated"] = prev_truncated
        cache["_errors"] = errors
        if errors:
            # Keep the old date so the next run retries from the same point.
            print(f"\n    warning: {project}: {len(errors)} GitHub request(s) failed, "
                  f"will retry next run (first: {errors[0]})")
        else:
            cache["_fetched_at"] = datetime.now(UTC).strftime("%Y-%m-%d")
        CACHE.save_cache(project, cache, config, _COLLECTOR_NAME, indent=None)
        return _build_result_from_cache(project, "github", cache, org=org, repos=repos)

    # No cache, or one from an older layout: full 12-month fetch
    since = CACHE.twelve_months_ago()
    max_c, max_p = _page_caps(config)
    errors = []
    pr_store: dict = {}
    repos_data, truncated = _aggregate_github_monthly(
        repos, org, since, token, project=project, progress=progress,
        max_commit_pages=max_c, max_pr_pages=max_p, max_review_prs=_review_cap(config),
        bots=bot_config(config),
        errors=errors, pr_store=pr_store,
    )
    if errors:
        print(f"\n    warning: {project}: {len(errors)} GitHub request(s) failed, "
              f"will retry next run (first: {errors[0]})")
        if cache and "repos_data" in cache:
            # Keep the old cache. It is complete for what it holds; a partial
            # rebuild would replace good data with less.
            cache["_errors"] = errors
            return _build_result_from_cache(project, "github", cache, org=org, repos=repos)
    for repo_name, records in pr_store.items():
        _collect_closures(org, repo_name, records, token, config)
    # An empty _fetched_at makes the next run re-fetch the full window.
    fetched_at = "" if errors else datetime.now(UTC).strftime("%Y-%m-%d")

    cache_data = {
        "_schema": SCHEMA_VERSION,
        "_fetched_at": fetched_at,
        "_project": project,
        "_vcs": "github",
        "_org": org,
        "_repos": repos,
        "repos_data": repos_data,
        "prs": pr_store,
        "_truncated": truncated,
        "_errors": errors,
    }
    CACHE.save_cache(project, cache_data, config, _COLLECTOR_NAME, indent=None)
    return _build_result_from_cache(project, "github", cache_data, org=org, repos=repos)


# ---------------------------------------------------------------------------
# SVN backend
# ---------------------------------------------------------------------------

def _parse_svn_log_xml(xml_text: str) -> list[dict]:
    """Parse `svn log --xml` output into a list of {date, author} dicts."""
    import re

    entries = []
    for entry_match in re.finditer(
        r'<logentry[^>]*>(.*?)</logentry>', xml_text, re.DOTALL
    ):
        block = entry_match.group(1)
        author_m = re.search(r'<author>(.*?)</author>', block)
        date_m = re.search(r'<date>(.*?)</date>', block)

        if date_m:
            try:
                dt = datetime.fromisoformat(
                    date_m.group(1).replace("Z", "+00:00")
                )
                author = author_m.group(1) if author_m else "unknown"
                entries.append({"date": dt, "author": author})
            except (ValueError, TypeError):
                pass

    return entries


def _aggregate_svn_monthly(svn_url: str, since: datetime, project: str) -> dict | None:
    """Fetch SVN log and return per-repo monthly data.

    Returns dict of {repo_name: {month_str: {commits, committers, committer_list,
    author_commits}}}
    (SVN has only one "repo" — the trunk URL — but we use the same structure)
    """
    since_str = since.strftime("%Y-%m-%d")
    cmd = [
        "svn", "log", "--xml", "-q",
        "-r", f"{{{since_str}}}:HEAD",
        svn_url,
    ]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            print(f"    warning: svn log failed for {project} {svn_url}: {result.stderr[:200]}")
            return None
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"    warning: svn log failed for {project} {svn_url}: {e}")
        return None

    entries = _parse_svn_log_xml(result.stdout)

    monthly_commits = defaultdict(int)
    monthly_committers = defaultdict(set)
    monthly_author_commits = defaultdict(lambda: defaultdict(int))

    for entry in entries:
        month = _month_key(entry["date"])
        monthly_commits[month] += 1
        monthly_committers[month].add(entry["author"])
        monthly_author_commits[month][entry["author"]] += 1

    all_months = sorted(monthly_commits.keys())
    monthly_data = {}
    for month in all_months:
        monthly_data[month] = {
            "commits": monthly_commits[month],
            "committers": len(monthly_committers[month]),
            "committer_list": sorted(monthly_committers[month]),
            "author_commits": dict(sorted(monthly_author_commits[month].items())),
        }

    # Use the last path segment of the URL as the "repo name"
    repo_name = svn_url.rstrip("/").rsplit("/", 1)[-1]
    return {repo_name: monthly_data} if monthly_data else {}


def collect_svn_activity(
    project: str,
    svn_url: str,
    config: dict,
    progress: str = "", # pylint: disable=unused-argument
) -> dict:
    """Collect commit activity from SVN, with caching. Same per-repo structure."""
    cache = CACHE.load_cache(project, config, _COLLECTOR_NAME)
    usable = _cache_usable(cache) and "repos_data" in cache

    if usable and CACHE.cache_is_current(cache):
        return _build_result_from_cache(project, "svn", cache, svn_url=svn_url)

    if usable and cache.get("repos_data"):
        fetched_at = cache.get("_fetched_at", "")
        since = _refresh_since(fetched_at) if fetched_at else CACHE.twelve_months_ago()
        fresh = _aggregate_svn_monthly(svn_url, since, project)
        if fresh is None:
            cache["_svn_failed"] = True
            return _build_result_from_cache(project, "svn", cache, svn_url=svn_url)
        cache.pop("_svn_failed", None)

        cached_repos = cache.get("repos_data", {})
        for repo_name, fresh_months in fresh.items():
            if repo_name not in cached_repos:
                cached_repos[repo_name] = {}
            for month_key, month_data in fresh_months.items():
                cached_repos[repo_name][month_key] = month_data

        cache["repos_data"] = cached_repos
        cache["_fetched_at"] = datetime.now(UTC).strftime("%Y-%m-%d")
        CACHE.save_cache(project, cache, config, _COLLECTOR_NAME, indent=None)
        return _build_result_from_cache(project, "svn", cache, svn_url=svn_url)

    # No cache, or one from an older layout: full fetch
    since = CACHE.twelve_months_ago()
    repos_data = _aggregate_svn_monthly(svn_url, since, project)
    if repos_data is None:
        fallback = {**(cache or {}), "_svn_failed": True}
        return _build_result_from_cache(project, "svn", fallback, svn_url=svn_url)

    cache_data = {
        "_schema": SCHEMA_VERSION,
        "_fetched_at": datetime.now(UTC).strftime("%Y-%m-%d"),
        "_project": project,
        "_vcs": "svn",
        "_svn_url": svn_url,
        "repos_data": repos_data,
    }
    CACHE.save_cache(project, cache_data, config, _COLLECTOR_NAME, indent=None)
    return _build_result_from_cache(project, "svn", cache_data, svn_url=svn_url)


# ---------------------------------------------------------------------------
# Result builder (from cache)
# ---------------------------------------------------------------------------

def _build_result_from_cache(
    project: str,
    vcs: str,
    cache: dict,
    org: str = None,
    repos: list[str] = None,
    svn_url: str = None,
) -> dict:
    """Build the output dict from cached per-repo monthly data.

    Output format (mirrors mailing list structure):
    {
        project, vcs, org/svn_url,
        active_repos: [
            {repo_name, commits, committers, monthly: {month: {commits, committers, ...}}}
        ],
        totals: {commits, committers, prs_opened, prs_merged},
        totals also has bot_commits, the bot share of commits (GitHub only)
        excluded: {draft_prs}   (GitHub only)
        community: {months, contributors, pull_requests}
    }

    Pull request counts come from the per-PR records in ``cache["prs"]``.
    A cache from before those records existed falls back to the monthly
    counts it holds.
    """
    cutoff = CACHE.twelve_months_ago_str()
    repos_data = cache.get("repos_data", {})
    pr_records = cache.get("prs")

    active_repos = []
    all_committers = set()
    total_commits = 0
    total_prs_opened = 0
    total_prs_merged = 0
    total_bot_commits = 0
    total_draft_prs = 0

    for repo_name in sorted(set(repos_data) | set(pr_records or {})):
        monthly = {k: dict(v) for k, v in repos_data.get(repo_name, {}).items()}
        if pr_records is not None:
            # Replace any monthly PR counts with ones worked out from the records.
            for data in monthly.values():
                for key in ("prs_opened", "prs_merged", "prs_closed", "draft_prs",
                            "bot_prs_opened", "bot_prs_merged"):
                    data.pop(key, None)
            for month, counts in community.pr_monthly_counts(
                pr_records.get(repo_name, {})
            ).items():
                monthly.setdefault(month, {}).update(counts)

        # Filter to 12-month window
        filtered = {k: v for k, v in monthly.items() if k >= cutoff}
        if not filtered:
            continue

        total_draft_prs += sum(d.get("draft_prs", 0) for d in filtered.values())

        # Bot commits are real commits: they count in the totals. The cache keeps
        # them apart from people's commits so the bot share can be shown.
        repo_bot_commits = sum(d.get("bot_commits", 0) for d in filtered.values())
        repo_commits = sum(d.get("commits", 0) for d in filtered.values()) + repo_bot_commits
        repo_prs_opened = sum(d.get("prs_opened", 0) for d in filtered.values())
        repo_prs_merged = sum(d.get("prs_merged", 0) for d in filtered.values())
        if repo_commits == 0 and repo_prs_opened == 0 and repo_prs_merged == 0:
            continue
        total_bot_commits += repo_bot_commits

        repo_committers = set()
        for d in filtered.values():
            repo_committers.update(d.get("committer_list", []))
            all_committers.update(d.get("committer_list", []))

        total_commits += repo_commits
        total_prs_opened += repo_prs_opened
        total_prs_merged += repo_prs_merged

        # Build output monthly (strip committer_list and author_commits)
        output_monthly = {}
        for month, data in sorted(filtered.items()):
            bots = data.get("bot_commits", 0)
            # "commits" includes bots. "committers" is people only: a bot is not
            # a member of the community, however many commits it makes.
            entry = {"commits": data.get("commits", 0) + bots,
                     "committers": data.get("committers", 0)}
            if bots:
                entry["bot_commits"] = bots
            if "prs_opened" in data:
                entry["prs_opened"] = data["prs_opened"]
                entry["prs_merged"] = data["prs_merged"]
                entry["prs_closed"] = data.get("prs_closed", 0)
                # Pull request counts above include bots. These are the bot share.
                if data.get("bot_prs_opened"):
                    entry["bot_prs_opened"] = data["bot_prs_opened"]
                if data.get("bot_prs_merged"):
                    entry["bot_prs_merged"] = data["bot_prs_merged"]
            output_monthly[month] = entry

        active_repos.append({
            "repo_name": repo_name,
            "commits": repo_commits,
            "committers": len(repo_committers),
            "monthly": output_monthly,
        })

    # Sort by commits descending (most active repos first)
    active_repos.sort(key=lambda r: r["commits"], reverse=True)

    result = {
        "project": project,
        "vcs": vcs,
        "active_repos": active_repos,
        "totals": {
            "commits": total_commits,
            "committers": len(all_committers),
        },
    }

    if vcs == "github":
        result["org"] = org or cache.get("_org", "apache")
        result["repos"] = cache.get("_repos", []) if repos is None else repos
        result["totals"]["prs_opened"] = total_prs_opened
        result["totals"]["prs_merged"] = total_prs_merged
        result["totals"]["bot_commits"] = total_bot_commits
        result["excluded"] = {
            "draft_prs": total_draft_prs,
        }
        truncated = {
            r: kinds for r, kinds in cache.get("_truncated", {}).items()
            if r in result["repos"]
        }
        result["truncated"] = bool(truncated)
        if truncated:
            result["truncated_repos"] = truncated
    elif vcs == "svn":
        result["svn_url"] = svn_url or cache.get("_svn_url", "")

    if vcs == "github":
        no_repos = not result["repos"]
        degraded = bool(cache.get("_errors") or result.get("truncated"))
        result["source_status"] = {
            "status": "n/a" if no_repos else "degraded" if degraded else "ok",
            "detail": "no repositories configured" if no_repos else
                      "request errors" if cache.get("_errors") else
                      "pagination cap reached" if result.get("truncated") else
                      "all configured repositories collected",
        }
    else:
        failed = cache.get("_svn_failed", False)
        result["source_status"] = {
            "status": "degraded" if failed else "ok",
            "detail": "Subversion log request failed" if failed else "Subversion log collected",
        }

    # Contributor and pull request health numbers. Only repos that appear in
    # the result count, so they match the commit totals above.
    shown = {r["repo_name"] for r in active_repos}
    result["community"] = community.compute_community(
        {r: m for r, m in repos_data.items() if r in shown},
        {r: p for r, p in pr_records.items() if r in shown} if pr_records is not None else None,
        cutoff,
        CACHE.current_month_str(),
    )

    return result



def _empty_result(project: str, vcs: str, url: str) -> dict:
    """Return an empty result dict when collection fails."""
    return {
        "project": project,
        "vcs": vcs,
        "url": url,
        "active_repos": [],
        "totals": {"commits": 0, "committers": 0},
    }


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def collect_git_activity(project: str, config: dict, progress: str = "") -> dict | None:
    """Collect VCS activity metrics for a project.

    Determines the correct backend (github/svn) from config and
    dispatches accordingly. Uses caching: past months are immutable,
    only the current month is re-fetched.

    Args:
        project: ASF project name.
        config: Full asfmetrics config dict.

    Returns:
        Activity dict with monthly time-series, or None on failure.
    """
    git_config = config.get("data_sources", {}).get("git", {})
    overrides = config.get("project_overrides", {}).get(project, {})

    # Determine VCS backend for this project
    vcs = overrides.get("vcs", git_config.get("backend", "github"))

    # Auto-detect SVN-only projects from repositories.json
    if vcs == "github" and not overrides.get("vcs"):
        repos_cache = get_cache_dir(config) / "repositories.json"
        if repos_cache.exists():
            with open(repos_cache, encoding='utf-8') as f:
                all_repos = json.load(f)
            # Check if project has SVN but no git repos
            has_svn = f"{project}-svn" in all_repos
            has_git = any(
                k == project or (k.startswith(f"{project}-") and not k.endswith("-svn"))
                for k in all_repos.keys()
            )
            if has_svn and not has_git:
                vcs = "svn"
                svn_url = all_repos.get(f"{project}-svn", "")
                if svn_url.startswith("http"):
                    return collect_svn_activity(project, svn_url.rstrip("/") + "/trunk", config, progress=progress)

    if vcs == "svn":
        # SVN backend
        svn_url = overrides.get("svn_path")
        if not svn_url:
            svn_url = SVN_PATH_CONVENTIONS.get(project)
        if not svn_url:
            svn_url = f"{ASF_SVN_BASE}/{project}/trunk"

        return collect_svn_activity(project, svn_url, config, progress=progress)

    elif vcs == "github":
        # GitHub backend
        org = overrides.get("github_org", git_config.get("org", "apache"))
        token = resolve_github_token(config)

        # Determine repos for this project
        repos = overrides.get("repos")
        if repos is None:
            # Try to load from the project map (built by github_repos.py)
            project_map_path = get_json_dir(config) / PROJECT_MAP_FILE
            if project_map_path.exists():
                with open(project_map_path, encoding='utf-8') as f:
                    project_map = json.load(f)
                if project in project_map:
                    repos = [
                        r["name"]
                        for r in project_map[project].get("repos", [])
                        if not r.get("archived")
                    ]

            # Fallback: just the project name
            if repos is None:
                repos = [project]

        return collect_github_activity(project, repos, org, token, config, progress=progress)

    else:
        print(f"    warning: unknown VCS backend '{vcs}' for {project}")
        return None
