"""Contributor and pull request health metrics.

Pure functions: they take the cached per-repo data and return numbers, with
no network access and no file access. The definitions follow the ones used
by the Iceberg and Cassandra project health sites, and CHAOSS where one
exists (https://chaoss.community/).

Inputs
------
repos_data: {repo: {"YYYY-MM": {"commits": n, "committer_list": [...],
             "author_commits": {author: n}}}}
prs:        {repo: {number: {"c": created, "m": merged, "x": closed, "d": 1}}}
            Times are ISO strings such as "2026-10-01T12:00:00Z". "m", "x"
            and "d" are left out when they do not apply.

Everything here ignores bots and draft pull requests, because the collector
already left them out of the commit data and marks drafts in the PR data.
"""

from datetime import UTC, datetime
from statistics import median

STALE_DAYS = 28
SUSTAINED_COMMITS = 5
ABSENCE_SHARE = 0.5


# --- Time helpers ---

def parse_time(value: str | None) -> datetime | None:
    """Parse an ISO time string such as 2026-10-01T12:00:00Z. None if unusable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def month_range(start: str, end: str) -> list[str]:
    """Return every YYYY-MM from start to end, inclusive."""
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    months = []
    while (y, m) <= (ey, em):
        months.append(f"{y}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return months


def month_end(month: str, now: datetime) -> datetime:
    """Return the instant a month ends, or ``now`` for the month still running."""
    y, m = int(month[:4]), int(month[5:7])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    end = datetime(y, m, 1, tzinfo=UTC)
    return min(end, now)


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


# --- Pull request counts per month ---

def _first_review_metrics(prs: dict, months: list[str]) -> dict:
    """Group the raw review latencies by when the review was submitted."""
    samples: dict[str, list[float]] = {month: [] for month in months}
    checked = eligible = 0
    for records in prs.values():
        for rec in records.values():
            created = parse_time(rec.get("c"))
            if rec.get("d") or created is None:
                continue
            eligible += 1
            checked += bool(rec.get("v"))
            review = parse_time(rec.get("r"))
            if review is None or review < created:
                continue
            month = review.strftime("%Y-%m")
            if month in samples:
                hours = (review - created).total_seconds() / 3600
                samples[month].append(hours)
                quarter = f"{review.year}-Q{(review.month - 1) // 3 + 1}"
                samples.setdefault(quarter, []).append(hours)
    return {
        "median_hours_to_first_review": {
            period: _round(median(hours)) if hours else None for period, hours in samples.items()
        },
        "reviewed_n": {period: len(hours) for period, hours in samples.items()},
        "review_coverage": {"checked": checked, "eligible": eligible},
    }


def pr_monthly_counts(pr_records: dict) -> dict[str, dict]:
    """Count pull requests per month for one repo.

    Returns {month: {prs_opened, prs_merged, prs_closed, draft_prs,
    bot_prs_opened, bot_prs_merged}}.
    Opened is counted in the month the PR was created, merged in the month it
    was merged, closed (without a merge) in the month it was closed. Drafts
    are counted apart and left out of the other three.

    Pull requests opened by a bot (``"b": 1``) are part of opened, merged and
    closed, like any other. The two ``bot_`` counts are the bot share of
    opened and merged, so a chart can split each bar into people and bots.
    """
    counts: dict[str, dict] = {}

    def bucket(month: str) -> dict:
        return counts.setdefault(month, {
            "prs_opened": 0, "prs_merged": 0, "prs_closed": 0, "draft_prs": 0,
            "bot_prs_opened": 0, "bot_prs_merged": 0,
        })

    for rec in pr_records.values():
        created = rec.get("c") or ""
        if len(created) < 7:
            continue
        if rec.get("d"):
            bucket(created[:7])["draft_prs"] += 1
            continue
        is_bot_pr = bool(rec.get("b"))
        bucket(created[:7])["prs_opened"] += 1
        if is_bot_pr:
            bucket(created[:7])["bot_prs_opened"] += 1
        if rec.get("m"):
            bucket(rec["m"][:7])["prs_merged"] += 1
            if is_bot_pr:
                bucket(rec["m"][:7])["bot_prs_merged"] += 1
        elif rec.get("x"):
            bucket(rec["x"][:7])["prs_closed"] += 1
    return counts


# --- Contributors ---

def _author_counts(month_data: dict) -> dict[str, int] | None:
    """Commits per author for one month, or None if only names were stored."""
    counts = month_data.get("author_commits")
    return counts if isinstance(counts, dict) else None


def _authors(month_data: dict) -> set[str]:
    counts = _author_counts(month_data)
    if counts is not None:
        return set(counts)
    return set(month_data.get("committer_list", []))


def absence_factor(commit_counts: dict[str, int], share: float = ABSENCE_SHARE) -> int | None:
    """Smallest number of people whose commits reach ``share`` of all commits.

    A low number means the project depends on few people. None if no commits.
    """
    total = sum(commit_counts.values())
    if total <= 0:
        return None
    running = 0
    for i, n in enumerate(sorted(commit_counts.values(), reverse=True), 1):
        running += n
        if running >= share * total:
            return i
    return len(commit_counts)


def concentration(commit_counts: dict[str, int]) -> float | None:
    """Concentration of commits among the people who committed.

    The sum of squared commit shares. 1/N means an even split among N people,
    1.0 means one person made every commit. None if no commits.
    """
    total = sum(commit_counts.values())
    if total <= 0:
        return None
    return sum((n / total) ** 2 for n in commit_counts.values())


def contributor_metrics(repos_data: dict, months: list[str]) -> dict:
    """Contributor numbers per month for the whole project (all repos together).

    ``months`` are the months to report. First-seen dates use every month in
    ``repos_data``, so they get more accurate as the cache keeps older months.
    """
    # Merge repos: per month, commits per author across the project.
    per_month_counts: dict[str, dict[str, int]] = {}
    per_month_names: dict[str, set[str]] = {}
    has_counts: dict[str, bool] = {}
    for monthly in repos_data.values():
        for month, data in monthly.items():
            per_month_names.setdefault(month, set()).update(_authors(data))
            counts = _author_counts(data)
            if counts is None:
                if data.get("commits", 0) > 0:
                    has_counts[month] = False
                continue
            has_counts.setdefault(month, True)
            merged = per_month_counts.setdefault(month, {})
            for author, n in counts.items():
                merged[author] = merged.get(author, 0) + n

    history = sorted(m for m, names in per_month_names.items() if names)
    history_start = history[0] if history else None

    first_seen: dict[str, str] = {}
    for month in history:
        for author in per_month_names[month]:
            first_seen.setdefault(author, month)

    active, new, conc = {}, {}, {}
    for month in months:
        names = per_month_names.get(month, set())
        active[month] = len(names)
        # The first month of history would count everyone as new.
        if history_start is None or month <= history_start:
            new[month] = None
        else:
            new[month] = sum(1 for a in names if first_seen.get(a) == month)
        if has_counts.get(month) is False:
            conc[month] = None
        else:
            conc[month] = _round(concentration(per_month_counts.get(month, {})), 3)

    # Window-wide numbers need counts from every month that has commits.
    window_counts: dict[str, int] = {}
    complete = True
    for month in months:
        if has_counts.get(month) is False:
            complete = False
        for author, n in per_month_counts.get(month, {}).items():
            window_counts[author] = window_counts.get(author, 0) + n

    sustained = absence = None
    if complete and window_counts:
        sustained = sum(1 for n in window_counts.values() if n >= SUSTAINED_COMMITS)
        absence = absence_factor(window_counts)

    return {
        "active": active,
        "new": new,
        "concentration": conc,
        "sustained": sustained,
        "absence_factor": absence,
        "history_start": history_start,
    }


# --- Pull requests ---

def _merge_rankings(prs: dict, months: list[str]) -> dict:
    """Rank non-draft pull requests merged in the displayed window."""
    eligible_months = set(months)
    completed = []
    for repo, records in prs.items():
        for number, record in records.items():
            if record.get("d"):
                continue
            created = parse_time(record.get("c"))
            merged = parse_time(record.get("m"))
            if (created is not None and merged is not None and merged >= created
                    and merged.strftime("%Y-%m") in eligible_months):
                completed.append(((merged - created).total_seconds(), repo, str(number)))
    completed.sort()

    def describe(entries):
        return [
            {"repo": repo, "number": number, "hours_to_merge": _round(seconds / 3600)}
            for seconds, repo, number in entries
        ]

    return {
        "fastest_merged": describe(completed[:5]),
        "slowest_merged": describe(reversed(completed[-5:])),
    }


def pr_health_metrics(prs: dict, months: list[str], now: datetime | None = None) -> dict:
    """Pull request health per month for the whole project.

    For each month: how many PRs were open when it ended, their median age in
    days, the share that were at least STALE_DAYS old, and the median hours
    from opening to merge for PRs merged that month.
    """
    now = now or datetime.now(UTC)

    parsed = []
    stale_bot_closed = dict.fromkeys(months, 0)
    checked = eligible = 0
    for repo_prs in prs.values():
        for rec in repo_prs.values():
            if rec.get("d"):
                continue
            created = parse_time(rec.get("c"))
            if created is None:
                continue
            merged = parse_time(rec.get("m"))
            closed = merged or parse_time(rec.get("x"))
            parsed.append((created, merged, closed))
            if closed and not merged:
                month = closed.strftime("%Y-%m")
                if month in stale_bot_closed:
                    eligible += 1
                    if "s" not in rec:
                        stale_bot_closed[month] = None
                    else:
                        checked += 1
                        if stale_bot_closed[month] is not None:
                            stale_bot_closed[month] += rec["s"]

    open_at_end, median_age, stale_share, median_merge, merged_n = {}, {}, {}, {}, {}
    for month in months:
        end = month_end(month, now)
        ages = [
            (end - created).total_seconds() / 86400
            for created, _merged, closed in parsed
            if created < end and (closed is None or closed >= end)
        ]
        open_at_end[month] = len(ages)
        median_age[month] = _round(median(ages)) if ages else None
        stale_share[month] = (
            _round(sum(1 for a in ages if a >= STALE_DAYS) / len(ages), 3) if ages else None
        )

        hours = [
            (merged - created).total_seconds() / 3600
            for created, merged, _closed in parsed
            if merged is not None and merged.strftime("%Y-%m") == month
        ]
        merged_n[month] = len(hours)
        median_merge[month] = _round(median(hours)) if hours else None

    return {
        **_merge_rankings(prs, months),
        "open_at_end": open_at_end,
        "median_open_age_days": median_age,
        "stale_share": stale_share,
        "stale_bot_closed": stale_bot_closed,
        "closure_coverage": {"checked": checked, "eligible": eligible},
        "median_hours_to_merge": median_merge,
        "merged_n": merged_n,
        **_first_review_metrics(prs, months),
        "stale_days": STALE_DAYS,
    }


def _quarter_key(month: str) -> str:
    """Return a calendar-quarter label such as ``2026-Q4``."""
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year}-Q{((mon - 1) // 3) + 1}"


def _quarter_groups(months: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for month in months:
        groups.setdefault(_quarter_key(month), []).append(month)
    return groups


def quarterly_metrics(
    repos_data: dict, prs: dict | None, months: list[str], now: datetime, monthly_metrics: dict,
) -> dict:
    """Build quarter-level values from raw records rather than summing monthly uniques."""
    groups = _quarter_groups(months)
    merge_hours: dict[str, list[float]] = {}
    for records in (prs or {}).values():
        for record in records.values():
            if record.get("d"):
                continue
            created = parse_time(record.get("c"))
            merged = parse_time(record.get("m"))
            if created and merged and merged.strftime("%Y-%m") in months:
                quarter = _quarter_key(merged.strftime("%Y-%m"))
                merge_hours.setdefault(quarter, []).append((merged - created).total_seconds() / 3600)
    contributors = {"active": {}, "new": {}, "concentration": {}}
    pull_requests = {
        "open_at_end": {}, "median_open_age_days": {}, "stale_share": {},
        "median_hours_to_merge": {}, "stale_bot_closed": {},
    }

    full_contrib = monthly_metrics["contributors"]
    history_start = full_contrib.get("history_start")
    for quarter, qmonths in groups.items():
        # Re-run contributor aggregation over the whole quarter so one person
        # active in several months is counted once and concentration uses all commits.
        names, counts, complete_counts = set(), {}, True
        for monthly in repos_data.values():
            for month in qmonths:
                data = monthly.get(month, {})
                names.update(_authors(data))
                author_counts = _author_counts(data)
                if author_counts is None and data.get("commits", 0):
                    complete_counts = False
                for author, count in (author_counts or {}).items():
                    counts[author] = counts.get(author, 0) + count
        contributors["active"][quarter] = len(names)
        contributors["concentration"][quarter] = (
            _round(concentration(counts), 3) if complete_counts else None
        )
        new_values = [full_contrib["new"].get(m) for m in qmonths]
        contributors["new"][quarter] = (
            None if any(v is None for v in new_values) else sum(new_values)
        )

        if prs is not None:
            ph = monthly_metrics["pull_requests"]
            last = qmonths[-1]
            pull_requests["open_at_end"][quarter] = ph["open_at_end"].get(last)
            pull_requests["median_open_age_days"][quarter] = ph["median_open_age_days"].get(last)
            pull_requests["stale_share"][quarter] = ph["stale_share"].get(last)
            closures = [ph["stale_bot_closed"][m] for m in qmonths]
            pull_requests["stale_bot_closed"][quarter] = None if None in closures else sum(closures)
            merge_samples = merge_hours.get(quarter, [])
            pull_requests["median_hours_to_merge"][quarter] = (
                _round(median(merge_samples)) if merge_samples else None
            )

    result = {
        "periods": list(groups),
        "partial_period": _quarter_key(now.strftime("%Y-%m")),
        "incomplete_periods": [
            q for q, ms in groups.items()
            if len(ms) < 3 or not ms[0].endswith(("01", "04", "07", "10"))
        ],
        "contributors": contributors,
        "history_start": history_start,
    }
    if prs is not None:
        pull_requests["stale_days"] = STALE_DAYS
        result["pull_requests"] = pull_requests
    return result


def compute_community(
    repos_data: dict,
    prs: dict | None,
    start_month: str,
    end_month: str,
    now: datetime | None = None,
) -> dict:
    """Build the ``community`` block written next to each project's git data."""
    months = month_range(start_month, end_month)
    result = {
        "months": months,
        "partial_month": end_month,
        "contributors": contributor_metrics(repos_data, months),
    }
    if prs is not None:
        result["pull_requests"] = pr_health_metrics(prs, months, now)
    result["quarterly"] = quarterly_metrics(repos_data, prs, months, now or datetime.now(UTC), result)
    return result
