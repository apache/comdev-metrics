"""Mailing list discovery and metrics collector using the Pony Mail Foal API.

On each run:
1. Discovers all mailing lists via preferences.json
2. Filters to lists with traffic in the last 12 months ("recently active")
3. Collects volume/poster stats for active lists

Aggressive caching:
  - Past months are immutable. Once we have data for a completed month,
    we never re-fetch it.
  - Only the current month (which is still in progress) is refreshed on
    each run.
  - Cache stored in: <json_dir>/_cache/mailing_lists/<project>.json

API Reference: Pony Mail Foal uses POST with JSON body to /api/*.json.
See: incubator-ponymail-foal/docs/API.md
"""

from datetime import UTC, datetime
import threading
from concurrent.futures import ThreadPoolExecutor
import re
import httpx

from asfmetrics import replies as REPLIES
from asfmetrics.collectors import cache as CACHE



PONYMAIL_API = "https://lists.apache.org/api/"

# Lists with no messages in this window are excluded from the dashboard
ACTIVITY_THRESHOLD = "12M"  # Full year — trends need context beyond a single quarter


_COLLECTOR_NAME = "mailing_lists"

# Bump when the cache layout or the way its numbers are made changes in a
# way old months cannot be corrected for. A cache from an older layout is
# rebuilt with one full fetch, and kept if that rebuild fails.
#   2: participants counted by name and address (list-rewritten senders
#      were merged into one person); per-month reply numbers added
SCHEMA_VERSION = 2

# Max concurrent per-month numparts requests to the Pony Mail API. Kept
# deliberately low (4) to stay a polite consumer of a shared community API
# and avoid rate-limiting/blacklisting. Do not raise without checking ASF
# infra tolerance.
_MAX_CONCURRENCY = 4
_PONYMAIL_REQUESTS = threading.BoundedSemaphore(_MAX_CONCURRENCY)


def _widen_timespan_one_month(timespan: str) -> str:
    """Return a Pony Mail timespan one month wider than ``timespan``.

    e.g. "12M" -> "13M". Used so the fetched ``emails[]`` array reaches
    back far enough to cover the participant window's boundary month (which
    starts one month before the 12-month reporting cutoff). Without this the
    boundary month's messages exist in ``active_months`` (full history) but
    have no ``emails[]`` entries, so the client-side participant count for
    that month is 0 on low-volume lists. Falls back to the input unchanged
    if it is not the expected "<n>M" form.
    """
    m = re.fullmatch(r"(\d+)M", timespan.strip())
    if not m:
        return timespan
    return f"{int(m.group(1)) + 1}M"

# Above this many messages in a single month, the stats.json ``emails[]``
# array is capped by the server and does NOT contain every message — so a
# client-side distinct-sender count computed from it would undercount (and
# can miss whole months entirely). For any such month we instead make one
# lightweight per-month call and trust the server's ``numparts`` aggregate.
# Months at or below this count return a complete ``emails[]`` and are
# counted client-side with GitHub-identity normalization (cheaper: no extra
# call, and honours the (via GitHub) dedupe). Tune if the observed cap moves.
EMAILS_CAP_THRESHOLD = 500


# Matches Pony Mail's "(via GitHub)" relay wrapper, e.g.
#   "rbowen (via GitHub)" <git@apache.org>
# The underlying human is the leading token before the wrapper.
_VIA_GITHUB_RE = re.compile(r"\s*\(via GitHub\)\s*", re.IGNORECASE)

# Matches the " via dev" suffix that mailing list software adds when it
# rewrites a sender to get past DMARC checks, e.g.
#   "Daniel Weeks via dev" <dev@iceberg.apache.org>
# The address is then the list's own, shared by every such sender.
_VIA_LIST_RE = re.compile(r"\s+via\s+[\w.-]+\s*$", re.IGNORECASE)


def _normalize_sender(raw_from: str) -> str | None:
    """Reduce a raw ``emails[].from`` value to a stable participant key.

    - Strips display-name quoting and the surrounding ``<addr>``.
    - Collapses ``"name (via GitHub)"`` relayed senders to the underlying
      username, so every message relayed for one person is one participant.
    - Collapses ``"Name via dev"`` rewritten senders to the name, because
      their address is the list's own and says nothing about the person.
    - Otherwise keys on the display name AND the address. Pony Mail shortens
      addresses (``ch...@gmail.com``), so the address alone would merge
      different people. This matches how Pony Mail counts distinct senders
      itself (its ``numparts``).

    Returns a lowercased key, or None if nothing usable is found.

    Known limitation (accepted, Sep 2026): the same human who posts both
    via a relay (keyed on name) AND via direct email (keyed on name and
    address) counts as two distinct participants, because there is no
    reliable mapping between them in the archive payload. Pony Mail's own
    count does the same. A person who writes under two display names also
    counts twice.
    """
    if not raw_from:
        return None
    s = raw_from.strip()

    # Split display name from <address> if present.
    addr = None
    name = s
    m = re.match(r"^(.*?)<([^>]+)>\s*$", s)
    if m:
        name = m.group(1).strip()
        addr = m.group(2).strip().lower()

    name = name.strip().strip('"').strip()
    is_via_github = bool(_VIA_GITHUB_RE.search(name))
    name = _VIA_GITHUB_RE.sub("", name).strip().strip('"').strip()

    # For GitHub relays the address is a shared bot address (e.g.
    # git@apache.org / *@github.com), so the username in the display name
    # is the real identity — key on that.
    if is_via_github and name:
        return f"gh:{name.lower()}"

    # Same for list-rewritten senders: the address is the list's.
    if _VIA_LIST_RE.search(name):
        name = _VIA_LIST_RE.sub("", name).strip().strip('"').strip()
        if name:
            return f"via:{name.lower()}"

    if addr and name:
        return f"{name.lower()}|{addr}"
    if addr:
        return addr
    return name.lower() or None


def _participants_by_month(emails: list) -> dict[str, int]:
    """Count distinct normalized senders per calendar month.

    Args:
        emails: The ``emails[]`` array from a full (non-quick) stats.json
            response. Each entry has ``from`` and ``epoch``.

    Returns:
        Dict of {YYYY-MM: distinct_sender_count}.
    """
    buckets: dict[str, set] = {}
    for e in emails or []:
        epoch = e.get("epoch")
        if epoch is None:
            continue
        dt = datetime.fromtimestamp(epoch, tz=UTC)
        month_key = f"{dt.year}-{dt.month:02d}"
        key = _normalize_sender(e.get("from", ""))
        if key is None:
            continue
        buckets.setdefault(month_key, set()).add(key)
    return {m: len(s) for m, s in buckets.items()}


# Module-level counter so the CLI can report how many per-month API calls
# the hybrid strategy actually made on a run (timing/observability).
_MONTH_CALLS = 0
# Guards _MONTH_CALLS since per-month calls now run on a thread pool.
_MONTH_CALLS_LOCK = threading.Lock()


def _pony_post(url: str, payload: dict):
    """Make a Pony Mail request while respecting the process-wide limit."""
    with _PONYMAIL_REQUESTS:
        return httpx.post(url, json=payload, timeout=30)


def reset_call_counter() -> None:
    """Reset the per-month API call counter (call once at run start)."""
    global _MONTH_CALLS
    with _MONTH_CALLS_LOCK:
        _MONTH_CALLS = 0


def get_call_counter() -> int:
    """Return the number of per-month numparts calls made so far."""
    with _MONTH_CALLS_LOCK:
        return _MONTH_CALLS


def _fetch_month_numparts(
    list_name: str,
    domain: str,
    month_key: str,
    base_url: str = PONYMAIL_API,
) -> int | None:
    """Fetch the server-side distinct-participant count for ONE month.

    Makes a single ``stats.json`` call scoped to ``month_key`` (YYYY-MM)
    and returns its ``numparts``. Used for high-volume months where the
    ``emails[]`` array is capped and a client-side count is unreliable.

    The response for a single month is small regardless of the list's
    overall volume, so this is a lightweight call.

    Returns the month's numparts, or None on failure.
    """
    global _MONTH_CALLS
    url = f"{base_url}stats.json"
    payload = {"list": list_name, "domain": domain, "d": month_key}
    try:
        with _MONTH_CALLS_LOCK:
            _MONTH_CALLS += 1
        resp = _pony_post(url, payload)
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    return data.get("numparts", 0)


def _participants_by_month_hybrid(
    list_name: str,
    domain: str,
    active_months: dict[str, int],
    emails: list,
    base_url: str = PONYMAIL_API,
    only_months: set[str] | None = None,
    failures: set[str] | None = None,
) -> dict[str, int]:
    """Compute distinct participants per month using the hybrid strategy.

    - For months whose message count is at or below EMAILS_CAP_THRESHOLD,
      the ``emails[]`` array is complete: count normalized distinct senders
      client-side (cheap, honours (via GitHub) dedupe).
    - For high-volume months (count > threshold), ``emails[]`` is capped,
      so make one per-month ``numparts`` call each and trust the server.

    Args:
        active_months: {YYYY-MM: message_count} for this list (the window).
        emails: the ``emails[]`` array from the same response.
        only_months: if given, restrict computation to these month keys
            (used by incremental refresh to only touch the current window).

    Returns:
        {YYYY-MM: distinct_participant_count}.
    """
    # Base client-side counts from the (possibly capped) emails[] array.
    client_counts = _participants_by_month(emails)

    result: dict[str, int] = {}
    api_months: list[str] = []
    for month_key, msg_count in active_months.items():
        if only_months is not None and month_key not in only_months:
            continue
        if msg_count > EMAILS_CAP_THRESHOLD:
            # emails[] unreliable for this month → needs an authoritative
            # per-month call (collected below and run concurrently).
            api_months.append(month_key)
        else:
            # Small month → emails[] is complete; client-side count is exact.
            result[month_key] = client_counts.get(month_key, 0)

    # Run the per-month numparts calls concurrently, but bounded to
    # _MAX_CONCURRENCY to stay polite to the shared Pony Mail API. Each
    # call falls back to the client-side count if it fails.
    if api_months:
        def _one(mk: str) -> tuple[str, int, bool]:
            np = _fetch_month_numparts(list_name, domain, mk, base_url)
            return mk, (np if np is not None else client_counts.get(mk, 0)), np is not None

        workers = min(_MAX_CONCURRENCY, len(api_months))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for mk, count, ok in pool.map(_one, api_months):
                result[mk] = count
                if not ok and failures is not None:
                    failures.add(mk)

    return result



def invalidate_cache(config: dict) -> None:
    """Remove all mailing list cache files."""
    CACHE.invalidate(config, _COLLECTOR_NAME)






def discover_lists(base_url: str = PONYMAIL_API) -> dict:
    """Discover all mailing lists from the Pony Mail preferences endpoint.

    Returns:
        Dict of {domain: {list_name: count, ...}, ...}
        e.g. {"httpd.apache.org": {"dev": 1523, "users": 890}}
    """
    url = f"{base_url}preferences.json"
    try:
        resp = _pony_post(url, {})
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"    warning: failed to discover lists: {e}")
        return {}

    return data.get("lists", {})


def collect_list_stats(
    list_name: str,
    domain: str,
    base_url: str = PONYMAIL_API,
    timespan: str = ACTIVITY_THRESHOLD,
    quick: bool = False,
) -> dict | None:
    """Fetch stats for a single mailing list.

    Uses the Foal stats.json endpoint (POST with JSON body).

    Args:
        list_name: List name prefix (e.g. "dev").
        domain: List domain (e.g. "httpd.apache.org").
        base_url: Pony Mail API base URL.
        timespan: Date filter in Pony Mail format (e.g. "6M", "3M").
        quick: If True, return summary stats only. Must be False (the
            default) to receive the per-message ``emails[]`` array that
            participant-per-month counting relies on. quick=True sets
            numparts=0 and omits emails[] entirely.

    Returns:
        Stats dict with hits, numparts, no_threads, etc. or None on failure.
    """
    data, _ok = _request_list_stats(list_name, domain, base_url, timespan, quick)
    return data


def _request_list_stats(
    list_name: str,
    domain: str,
    base_url: str = PONYMAIL_API,
    timespan: str = ACTIVITY_THRESHOLD,
    quick: bool = False,
) -> tuple[dict | None, bool]:
    """Fetch stats for one list, telling "no mail" apart from "request failed".

    Returns (data, ok). ``ok`` is False only when the request or its reply
    failed. A list with no messages in the window gives (None, True).
    """
    url = f"{base_url}stats.json"
    payload = {
        "list": list_name,
        "domain": domain,
        "d": f"lte={timespan}",
    }
    if quick:
        payload["quick"] = True

    try:
        resp = _pony_post(url, payload)
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return None, False

    # No messages in this window
    if data.get("hits", 0) == 0:
        return None, True

    return data, True


def _backfill_missing_participants(
    list_name: str,
    domain: str,
    active_months: dict[str, int],
    participants: dict[str, int],
    base_url: str = PONYMAIL_API,
    skip: set[str] | None = None,
    failures: set[str] | None = None,
) -> int:
    """Fill in participant counts for window months that have mail but no count.

    Past months are never refetched, so a month whose participant count was
    recorded as 0 (or never recorded) stays wrong forever. That happened to
    caches built while stats.json was called with quick=True, which drops
    the sender from emails[] and zeroes numparts.

    For each month in the participant window with messages > 0 and a
    missing or zero participant count, make one per-month numparts call.
    Once repaired the month is nonzero, so it costs nothing on later runs.

    Modifies ``participants`` in place. Returns the number of months repaired.
    """
    window_start = CACHE.participant_window_start_str()
    skip = skip or set()
    missing = sorted(
        k for k, v in active_months.items()
        if k >= window_start and v > 0 and not participants.get(k) and k not in skip
    )
    repaired = 0
    for month_key in missing:
        np = _fetch_month_numparts(list_name, domain, month_key, base_url)
        if np:
            participants[month_key] = np
            repaired += 1
        elif failures is not None:
            failures.add(month_key)
    return repaired


def _fetch_current_month_stats(
    list_name: str,
    domain: str,
    base_url: str = PONYMAIL_API,
) -> dict | None:
    """Fetch stats for the current + previous month (2M window).

    Used for incremental cache updates. We use 2M (not 1M) because if
    the last run was late in the previous month, the previous month's
    final count may have increased since then. Two months guarantees
    we pick up the tail end of the previous month.
    """
    return collect_list_stats(list_name, domain, base_url, timespan="2M", quick=False)


def _fetch_current_month_stats_checked(
    list_name: str,
    domain: str,
    base_url: str = PONYMAIL_API,
) -> tuple[dict | None, bool]:
    """Like _fetch_current_month_stats, but also reports whether the request worked."""
    return _request_list_stats(list_name, domain, base_url, timespan="2M", quick=False)


def _archive_capped(stats: dict) -> bool:
    """The summary can count more messages than the archive response includes."""
    return stats.get("hits", 0) > len(stats.get("emails") or [])


def _replies_in_window(stats: dict, first_month: str) -> dict:
    """Reply numbers per month from a full-window ``stats.json`` reply.

    Only months from ``first_month`` on are kept, to bound the cache size.
    """
    found = REPLIES.reply_metrics(
        stats.get("thread_struct"), stats.get("emails"), _normalize_sender
    )
    return {m: v for m, v in found.items() if m >= first_month}


def _previous_month() -> str:
    now = datetime.now(UTC)
    year, month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    return f"{year}-{month:02d}"


def _merge_replies(list_data: dict, stats: dict) -> None:
    """Fold a 2-month refresh into the cached reply numbers.

    A thread's month is the month of its first message, and a 2-month fetch
    cuts off threads begun before it. So only the previous and the current
    month are taken from it. Earlier months stay as they were.
    """
    previous = _previous_month()
    found = REPLIES.reply_metrics(
        stats.get("thread_struct"), stats.get("emails"), _normalize_sender
    )
    cached = list_data.setdefault("replies_by_month", {})
    for m, values in found.items():
        if m >= previous:
            cached[m] = values


def _refresh_window_totals(
    list_name: str, domain: str, base_url: str, timespan: str, list_data: dict,
) -> bool:
    """Refresh the totals that cannot be added up from single months.

    The same person or thread can appear in several months, so participants
    and threads for the whole window need a request for the whole window.
    That is a large reply, so ask once per calendar month. Returns False if
    the request failed; the old totals then stay, and the next run retries.
    """
    this_month = CACHE.current_month_str()
    if list_data.get("totals_month") == this_month:
        return True
    stats, ok = _request_list_stats(list_name, domain, base_url, timespan)
    if ok:
        list_data["participants"] = (stats or {}).get("numparts", 0)
        list_data["threads"] = (stats or {}).get("no_threads", 0)
        list_data["totals_month"] = this_month
    return ok


def _fetch_full_list(
    list_name: str, domain: str, base_url: str, timespan: str,
) -> tuple[dict | None, bool, bool]:
    """Fetch one list from scratch, for the whole reporting window.

    Returns (entry, ok, incomplete). ``entry`` is None when the list had no
    mail or the request failed; ``ok`` is False only when it failed.
    """
    # Fetch one month wider than the reporting window so the emails[]
    # array covers the participant boundary month (see
    # _widen_timespan_one_month). active_months is full history either
    # way; only the emails[] coverage matters here.
    fetch_span = _widen_timespan_one_month(timespan)
    stats, ok = _request_list_stats(list_name, domain, base_url, fetch_span)
    if not stats:
        return None, ok, False
    active_months = stats.get("active_months", {})

    # Only compute participants for the reporting window; older
    # months are never shown and must not trigger per-month calls.
    # Use the participant-window start (one month earlier than the
    # 12-month cutoff) so the chart's leftmost bar always has a
    # participant value — see participant_window_start_str().
    cutoff = CACHE.participant_window_start_str()
    window_months = {k: v for k, v in active_months.items() if k >= cutoff}
    failed_months: set[str] = set()
    pbm = _participants_by_month_hybrid(
        list_name, domain, window_months,
        stats.get("emails", []), base_url,
        failures=failed_months,
    )
    return {
        "list_name": list_name,
        "list_id": f"{list_name}@{domain}",
        "messages": stats.get("hits", 0),
        "participants": stats.get("numparts", 0),
        "threads": stats.get("no_threads", 0),
        "totals_month": CACHE.current_month_str(),
        "active_months": active_months,
        "participants_by_month": pbm,
        "replies_by_month": _replies_in_window(stats, cutoff),
    }, True, bool(failed_months) or _archive_capped(stats)


def _add_missing_lists(
    domain: str, base_url: str, timespan: str, cache: dict,
) -> tuple[bool, bool]:
    """Add lists that are not in the cache but now have mail in the window.

    These are lists created, or used again, after the cache was built. Checked
    once per calendar month. Returns (ok, incomplete).
    """
    this_month = CACHE.current_month_str()
    if cache.get("_discovered_month") == this_month:
        return True, False
    discovered = discover_lists(base_url)  # empty when the request failed
    all_ok, any_incomplete = bool(discovered), False
    for list_name in discovered.get(domain, {}):
        list_id = f"{list_name}@{domain}"
        if list_id in cache["lists"]:
            continue
        entry, ok, incomplete = _fetch_full_list(list_name, domain, base_url, timespan)
        all_ok &= ok
        any_incomplete |= incomplete
        if entry:
            cache["lists"][list_id] = entry
    if all_ok:
        cache["_discovered_month"] = this_month
    return all_ok, any_incomplete


def collect_mailing_list_stats(
    project: str, config: dict,
    mail_domain_map: dict[str, str] | None = None,
) -> dict:
    """Collect mailing list statistics for a single project, with caching.

    Caching behavior:
      - If cache exists and was fetched this month: return cached data (no API calls).
      - If cache exists but is older than today: refresh the current and previous
        month, and once per calendar month also the whole-window totals and any
        lists that are new.
      - If no cache: full fetch, then cache the result.

    Past months are immutable — once a month ends, its data never changes.
    Only the current (in-progress) month needs refreshing.

    Args:
        project: ASF project name (e.g. 'kafka', 'comdev').
        config: Full config dict.
        mail_domain_map: Optional mapping of project id → mailing list
            domain (e.g. ``{'comdev': 'community.apache.org'}``).

    Returns:
        Dict with per-list stats, or None if no active lists found.
    """
    base_url = (
        config.get("data_sources", {})
        .get("mailing_lists", {})
        .get("base_url", PONYMAIL_API)
    )
    timespan = (
        config.get("data_sources", {})
        .get("mailing_lists", {})
        .get("activity_threshold", ACTIVITY_THRESHOLD)
    )

    # Derive mailing list domain from Whimsy committee-info.json data.
    # Falls back to the standard {project}.apache.org pattern.
    if mail_domain_map:
        domain = mail_domain_map.get(project, f"{project}.apache.org")
    else:
        domain = f"{project}.apache.org"

    # Check cache
    cache = CACHE.load_cache(project, config, _COLLECTOR_NAME)
    old_cache = None
    if cache and cache.get("_schema", 1) < SCHEMA_VERSION:
        # An older layout: rebuild it below. Keep it to fall back on.
        old_cache, cache = cache, None

    if cache and CACHE.cache_is_current(cache):
        # Cache is fresh — return directly without any API calls
        return _build_result_from_cache(project, domain, timespan, cache)

    if cache and cache.get("lists"):
        # Cache exists but stale (from a previous month).
        # Past months are immutable — only refresh the current month.
        any_failed = False
        incomplete_archive = False
        for list_id, list_data in cache.get("lists", {}).items():
            list_name = list_data.get("list_name", list_id.split("@")[0])
            stats, ok = _fetch_current_month_stats_checked(list_name, domain, base_url)
            if not ok:
                any_failed = True
            if stats:
                months = stats.get("active_months", {})
                # Update current + previous month in the cached months
                # (2M window covers both; previous month may have grown since last fetch)
                cached_months = list_data.get("active_months", {})
                for month_key, count in months.items():
                    # Overwrite any month returned by the 2M window
                    # (current month + previous month)
                    cached_months[month_key] = count
                list_data["active_months"] = cached_months
                # Recompute participants for the refreshed months and merge.
                # Past months are immutable. active_months covers the whole
                # history even in a 2M reply, but emails[] does not, so counting
                # an older month from it would replace a good number with 0.
                # Use the hybrid strategy scoped to just the months this 2M
                # window returned, so a high-volume current month still gets
                # an authoritative per-month numparts call.
                refreshed = {m for m in months if m >= _previous_month()}
                failed_months: set[str] = set()
                fresh_parts = _participants_by_month_hybrid(
                    list_name, domain, cached_months,
                    stats.get("emails", []), base_url,
                    only_months=refreshed,
                    failures=failed_months,
                )
                cached_parts = list_data.get("participants_by_month", {})
                for month_key, pcount in fresh_parts.items():
                    cached_parts[month_key] = pcount
                # Repair older window months that have mail but a zero or
                # missing participant count (e.g. caches built under the
                # quick=True bug).
                backfill_failures: set[str] = set()
                _backfill_missing_participants(
                    list_name, domain, cached_months, cached_parts,
                    base_url, skip=refreshed, failures=backfill_failures,
                )
                incomplete_archive |= bool(failed_months or backfill_failures) or _archive_capped(stats)
                list_data["participants_by_month"] = cached_parts
                _merge_replies(list_data, stats)
                # Update totals from the full month range
                list_data["messages"] = sum(
                    v for k, v in cached_months.items()
                    if k >= CACHE.twelve_months_ago_str()
                )
            if not _refresh_window_totals(list_name, domain, base_url, timespan, list_data):
                any_failed = True

        ok, incomplete = _add_missing_lists(domain, base_url, timespan, cache)
        any_failed |= not ok
        incomplete_archive |= incomplete

        # Leave the date alone on request failure so the next run retries.
        if not any_failed:
            cache["_fetched_at"] = datetime.now(UTC).strftime("%Y-%m-%d")
        cache["_degraded"] = any_failed or incomplete_archive
        CACHE.save_cache(project, cache, config, _COLLECTOR_NAME)

        return _build_result_from_cache(project, domain, timespan, cache)

    # No cache (or an older layout) — full fetch
    # Discover all lists for this domain from preferences
    all_domain_lists = discover_lists(base_url)
    project_lists = list(all_domain_lists.get(domain, {}).keys())
    if old_cache and not project_lists:
        # Discovery failed or found nothing: do not rebuild blind.
        old_cache["_degraded"] = True
        return _build_result_from_cache(project, domain, timespan, old_cache)

    # If we can't discover, fall back to conventional names
    if not project_lists:
        project_lists = ["dev", "user", "users", "general"]

    active_lists = []
    cache_lists = {}
    rebuild_failed = False
    incomplete_archive = False

    for list_name in project_lists:
        list_entry, request_ok, incomplete = _fetch_full_list(list_name, domain, base_url, timespan)
        if not request_ok:
            rebuild_failed = True
        incomplete_archive |= incomplete
        if list_entry:
            active_lists.append(list_entry)
            cache_lists[list_entry["list_id"]] = list_entry

    if old_cache and (rebuild_failed or not active_lists):
        # A request failed during the rebuild. The old cache is complete for
        # what it holds; a partial rebuild would replace it with less.
        old_cache["_degraded"] = True
        return _build_result_from_cache(project, domain, timespan, old_cache)

    if not active_lists:
        return _build_result_from_cache(project, domain, timespan, {"_degraded": rebuild_failed})

    # Save cache
    cache_data = {
        "_schema": SCHEMA_VERSION,
        "_fetched_at": datetime.now(UTC).strftime("%Y-%m-%d"),
        "_project": project,
        "_domain": domain,
        "_discovered_month": CACHE.current_month_str(),
        "lists": cache_lists,
        "_degraded": rebuild_failed or incomplete_archive,
    }
    CACHE.save_cache(project, cache_data, config, _COLLECTOR_NAME)

    return {
        "project": project,
        "domain": domain,
        "timespan": timespan,
        "active_lists": active_lists,
        "source_status": {
            "status": "degraded" if rebuild_failed or incomplete_archive else "ok",
            "detail": "archive data incomplete or requests failed" if rebuild_failed or incomplete_archive else "all discovered lists collected",
        },
    }



def _build_result_from_cache(
    project: str,
    domain: str,
    timespan: str,
    cache: dict,
) -> dict:
    """Reconstruct the API result format from cached data.

    Filters to the 12-month window for the output.
    """
    cutoff = CACHE.twelve_months_ago_str()
    active_lists = []

    for list_id, list_data in cache.get("lists", {}).items():
        all_months = list_data.get("active_months", {})
        # Filter to 12-month window
        recent_months = {
            k: v for k, v in all_months.items() if k >= cutoff
        }
        if not recent_months:
            continue

        all_parts = list_data.get("participants_by_month", {})
        # Participants use a one-month-wider window than messages so the
        # chart's leftmost bar always has a value (see
        # participant_window_start_str()).
        parts_cutoff = CACHE.participant_window_start_str()
        recent_parts = {
            k: v for k, v in all_parts.items() if k >= parts_cutoff
        }

        active_lists.append({
            "list_name": list_data.get("list_name", list_id.split("@")[0]),
            "list_id": list_id,
            "messages": sum(recent_months.values()),
            "participants": list_data.get("participants", 0),
            "participants_by_month": recent_parts,
            # Peak monthly participants across the window — a defensible
            # single-number summary. (A true 12-month distinct union isn't
            # derivable from per-month counts; numparts in "participants"
            # is the API's window-wide distinct total.)
            "participants_peak_month": max(recent_parts.values(), default=0),
            "threads": list_data.get("threads", 0),
            "active_months": recent_months,
            "replies_by_month": {
                k: v for k, v in list_data.get("replies_by_month", {}).items()
                if k >= cutoff
            },
        })

    degraded = cache.get("_degraded", False)
    return {
        "project": project,
        "domain": domain,
        "timespan": timespan,
        "active_lists": active_lists,
        "source_status": {
            "status": "degraded" if degraded else "ok" if active_lists else "n/a",
            "detail": "archive data incomplete or requests failed" if degraded else
                      "served from cache" if active_lists else "no active lists",
        },
    }


def discover_all_active_projects(config: dict) -> list[str]:
    """Discover all projects that have at least one recently-active list.

    Queries the preferences.json endpoint to get all known lists,
    then returns projects whose domain has any list with recorded messages.

    Args:
        config: Full config dict.

    Returns:
        Sorted list of project names with mailing list activity.
    """
    base_url = (
        config.get("data_sources", {})
        .get("mailing_lists", {})
        .get("base_url", PONYMAIL_API)
    )

    print("    discovering mailing lists from Pony Mail...")
    all_lists = discover_lists(base_url)
    print(f"    found {len(all_lists)} domains")

    # Domain -> project name mapping
    # Most are simply project.apache.org, but some are different
    reverse_domain = {
        "community.apache.org": "comdev",
        "infra.apache.org": "infrastructure",
        "whimsical.apache.org": "whimsy",
    }

    active_projects = set()
    for domain, lists in all_lists.items():
        if not domain.endswith(".apache.org"):
            continue
        # Check if any list in this domain has messages
        if any(count > 0 for count in lists.values()):
            project = reverse_domain.get(domain, domain.replace(".apache.org", ""))
            active_projects.add(project)

    print(f"    {len(active_projects)} projects with mailing list activity")
    return sorted(active_projects)
