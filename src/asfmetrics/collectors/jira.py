"""Monthly counts of issues created and resolved in public ASF Jira projects."""

import re
from datetime import UTC, date, datetime, timedelta

import httpx

from asfmetrics.collectors import cache
from asfmetrics.community import month_range, parse_time


def _monthly_activity(key: str) -> dict:
    months = month_range(cache.twelve_months_ago_str(), cache.current_month_str())
    opened = dict.fromkeys(months, 0)
    resolved = dict.fromkeys(months, 0)
    # JQL evaluates dates in the server's time zone. Include a day of overlap
    # and assign each event to its UTC month from the actual timestamp.
    start = date.fromisoformat(months[0] + "-01") - timedelta(days=1)
    params = {
        "jql": (f'project = "{key}" AND (created >= "{start:%Y-%m-%d}" '
                f'OR resolutiondate >= "{start:%Y-%m-%d}") ORDER BY key ASC'),
        "fields": "created,resolutiondate",
        "maxResults": 100,
        "startAt": 0,
    }
    while True:
        response = httpx.get("https://issues.apache.org/jira/rest/api/2/search", params=params, timeout=30)
        response.raise_for_status()
        page = response.json()
        if page.get("startAt", params["startAt"]) != params["startAt"]:
            raise ValueError("Unexpected Jira page offset")
        for issue in page["issues"]:
            fields = issue["fields"]
            for name, counts in (("created", opened), ("resolutiondate", resolved)):
                if name == "resolutiondate" and fields[name] is None:
                    continue
                event = parse_time(fields[name])
                if event is None:
                    raise ValueError("Invalid issue timestamp")
                month = event.strftime("%Y-%m")
                if month in counts:
                    counts[month] += 1
        params["startAt"] += len(page["issues"])
        if params["startAt"] >= page["total"]:
            return {"opened": opened, "resolved": resolved}
        if not page["issues"]:
            raise ValueError("Incomplete Jira search results")


def collect_jira_activity(project: str, config: dict, *, force: bool = False) -> dict | None:
    """Only configured projects query Jira. Keep the last complete counts if a refresh fails."""
    key = config.get("project_overrides", {}).get(project, {}).get("jira_key")
    if not key:
        return None
    previous = cache.load_cache(project, config, "jira") or {}
    if previous.get("key") != key:
        previous = {}
    if not force and cache.cache_is_current(previous):
        return previous
    try:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError("Invalid Jira project key")
        counts = _monthly_activity(key)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        print(f"    warning: {project}: Jira activity unavailable: {exc}")
        return {**previous, "key": key, "status": "degraded"}
    result = {**counts, "key": key, "status": "ok", "_fetched_at": datetime.now(UTC).date().isoformat()}
    cache.save_cache(project, result, config, "jira")
    return result
