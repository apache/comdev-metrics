"""Bots and draft PRs are excluded from git counts (T2, T3)."""

from datetime import UTC, datetime

import httpx
import pytest

from asfmetrics import community
from asfmetrics.collectors import git_activity as GA

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
WHEN = datetime(2026, 10, 5, tzinfo=UTC)


@pytest.fixture
def fake_fetch(monkeypatch):
    commits = [
        {"date": WHEN, "author": "alice", "login": "alice", "name": "Alice", "email": "a@x.org"},
        {"date": WHEN, "author": "alice", "login": "alice", "name": "Alice", "email": "a@x.org"},
        {"date": WHEN, "author": "dependabot[bot]", "login": "dependabot[bot]", "name": "dependabot[bot]",
         "email": "1+dependabot[bot]@users.noreply.github.com"},
        {"date": WHEN, "author": "asfgit", "login": None, "name": "asfgit", "email": "git@apache.org"},
    ]
    prs = [
        {"number": 1, "created_at": "2026-10-01T00:00:00Z", "merged_at": "2026-10-02T00:00:00Z",
         "closed_at": "2026-10-02T00:00:00Z", "state": "closed", "draft": False, "author": "alice"},
        {"number": 2, "created_at": "2026-10-03T00:00:00Z", "merged_at": None, "closed_at": None,
         "state": "open", "draft": True, "author": "bob"},
        {"number": 3, "created_at": "2026-10-04T00:00:00Z", "merged_at": None, "closed_at": None,
         "state": "open", "draft": False, "author": "carol"},
    ]
    monkeypatch.setattr(GA, "_fetch_github_commits", lambda *a, **k: (commits, False))
    monkeypatch.setattr(GA, "_fetch_github_prs", lambda *a, **k: (prs, False))


def test_bots_excluded_and_author_counts_kept(fake_fetch):
    per_repo, _ = GA._aggregate_github_monthly(["x"], "apache", SINCE, None)
    m = per_repo["x"]["2026-10"]
    assert m["commits"] == 2
    assert m["committers"] == 1
    assert m["committer_list"] == ["alice"]
    assert m["author_commits"] == {"alice": 2}
    assert m["bot_commits"] == 2


def test_pr_records_stored_and_drafts_counted_apart(fake_fetch):
    store = {}
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, pr_store=store)
    assert store["x"]["1"] == {"c": "2026-10-01T00:00:00Z", "m": "2026-10-02T00:00:00Z",
                               "x": "2026-10-02T00:00:00Z"}
    assert store["x"]["2"]["d"] == 1
    assert store["x"]["3"] == {"c": "2026-10-04T00:00:00Z"}
    counts = community.pr_monthly_counts(store["x"])["2026-10"]
    assert counts == {"prs_opened": 2, "prs_merged": 1, "prs_closed": 0, "draft_prs": 1,
                      "bot_prs_opened": 0, "bot_prs_merged": 0}


def test_config_can_exempt_a_bot(fake_fetch):
    bots = (frozenset(), frozenset({"asfgit"}))
    per_repo, _ = GA._aggregate_github_monthly(["x"], "apache", SINCE, None, bots=bots)
    m = per_repo["x"]["2026-10"]
    assert m["commits"] == 3 and m["bot_commits"] == 1


def test_excluded_totals_in_result():
    """Only draft pull requests are left out. Bot commits are in the totals."""
    cache = {"repos_data": {"x": {"2099-01": {
        "commits": 2, "committers": 1, "committer_list": ["alice"],
        "prs_opened": 1, "prs_merged": 1, "prs_closed": 0,
        "bot_commits": 5, "draft_prs": 3,
    }}}}   # an older cache: PR counts come from the monthly fields
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    assert result["excluded"] == {"draft_prs": 3}
    assert result["totals"]["commits"] == 7 and result["totals"]["bot_commits"] == 5


# --- bot share, for the chart --------------------------------------------------

@pytest.fixture
def fake_fetch_with_bot_prs(monkeypatch):
    prs = [
        {"number": 1, "created_at": "2026-10-01T00:00:00Z", "merged_at": "2026-10-02T00:00:00Z",
         "closed_at": "2026-10-02T00:00:00Z", "state": "closed", "draft": False,
         "author": "dependabot[bot]"},
        {"number": 2, "created_at": "2026-10-03T00:00:00Z", "merged_at": None, "closed_at": None,
         "state": "open", "draft": False, "author": "alice"},
        {"number": 3, "created_at": "2026-10-04T00:00:00Z", "merged_at": None, "closed_at": None,
         "state": "open", "draft": False, "author": "some-project-bot"},
        {"number": 4, "created_at": "2026-10-05T00:00:00Z", "merged_at": None, "closed_at": None,
         "state": "open", "draft": False, "author": None},
    ]
    monkeypatch.setattr(GA, "_fetch_github_commits", lambda *a, **k: ([], False))
    monkeypatch.setattr(GA, "_fetch_github_prs", lambda *a, **k: (prs, False))


def test_bot_prs_are_marked_in_the_records(fake_fetch_with_bot_prs):
    store = {}
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, pr_store=store)
    assert store["x"]["1"]["b"] == 1                 # a "[bot]" account
    assert "b" not in store["x"]["2"]                # a person
    assert store["x"]["3"]["b"] == 1                 # a "-bot" suffix is a bot too
    assert "b" not in store["x"]["4"]                # no author at all: not a bot


def test_config_can_add_a_bot_author(fake_fetch_with_bot_prs):
    store = {}
    bots = (frozenset({"alice"}), frozenset())
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, bots=bots, pr_store=store)
    assert store["x"]["2"]["b"] == 1


def test_config_can_exempt_a_bot_author_from_pr_marking(fake_fetch_with_bot_prs):
    store = {}
    bots = (frozenset(), frozenset({"dependabot[bot]"}))
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, bots=bots, pr_store=store)
    assert "b" not in store["x"]["1"]


def _cache_for_chart():
    this_month = GA.CACHE.current_month_str()
    return {
        "_schema": GA.SCHEMA_VERSION,
        "repos_data": {"x": {this_month: {
            "commits": 10, "committers": 2, "committer_list": ["a", "b"],
            "author_commits": {"a": 6, "b": 4}, "bot_commits": 7,
        }}},
        "prs": {"x": {
            "1": {"c": f"{this_month}-01T00:00:00Z", "m": f"{this_month}-02T00:00:00Z", "b": 1},
            "2": {"c": f"{this_month}-03T00:00:00Z"},
            "3": {"c": f"{this_month}-04T00:00:00Z", "b": 1},
        }},
    }, this_month


def test_result_monthly_carries_the_bot_share():
    cache, month = _cache_for_chart()
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    entry = result["active_repos"][0]["monthly"][month]
    assert entry["commits"] == 17 and entry["bot_commits"] == 7      # all commits, and the bot share
    assert entry["committers"] == 2                                  # people only
    assert entry["prs_opened"] == 3 and entry["bot_prs_opened"] == 2  # bots are inside the PR total
    assert entry["prs_merged"] == 1 and entry["bot_prs_merged"] == 1


def test_result_leaves_out_bot_keys_when_there_are_none():
    this_month = GA.CACHE.current_month_str()
    cache = {"_schema": GA.SCHEMA_VERSION,
             "repos_data": {"x": {this_month: {"commits": 3, "committers": 1,
                                               "committer_list": ["a"], "bot_commits": 0}}},
             "prs": {"x": {"1": {"c": f"{this_month}-01T00:00:00Z"}}}}
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    entry = result["active_repos"][0]["monthly"][this_month]
    assert "bot_commits" not in entry
    assert "bot_prs_opened" not in entry and "bot_prs_merged" not in entry


def test_bot_commits_are_in_the_commit_totals():
    cache, _ = _cache_for_chart()
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    assert result["totals"]["commits"] == 17          # 10 by people, 7 by bots
    assert result["totals"]["bot_commits"] == 7       # the bot share
    assert result["totals"]["committers"] == 2        # a bot is not a committer
    assert result["totals"]["prs_opened"] == 3        # bots included here too
    assert result["active_repos"][0]["commits"] == 17


def test_a_repo_with_only_bot_commits_is_shown():
    this_month = GA.CACHE.current_month_str()
    cache = {"_schema": GA.SCHEMA_VERSION,
             "repos_data": {"x": {this_month: {"commits": 0, "committers": 0,
                                               "committer_list": [], "bot_commits": 12}}},
             "prs": {}}
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    assert result["totals"]["commits"] == 12 and result["totals"]["committers"] == 0
    assert result["active_repos"][0]["monthly"][this_month]["commits"] == 12


def test_contributor_measures_stay_people_only():
    cache, month = _cache_for_chart()
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    assert result["community"]["contributors"]["active"][month] == 2


def test_schema_three_is_needed_for_bot_marking():
    """A cache from before bot marking has no way to tell which PRs were bots."""
    assert GA._cache_usable({"_schema": 2}) is False
    assert GA._cache_usable({"_schema": 3}) is False
    assert GA._cache_usable({"_schema": 4}) is True


def test_review_request_cap_skips_drafts_and_reuses_cached_reviews(monkeypatch):
    def pr(number, draft=False):
        return {"number": number, "created_at": f"2026-10-0{number}T00:00:00Z", "draft": draft}

    monkeypatch.setattr(GA, "_fetch_github_commits", lambda *a, **kw: ([], False))
    monkeypatch.setattr(GA, "_fetch_github_prs", lambda *a, **kw: ([pr(1), pr(2), pr(3), pr(4, True)], False))
    calls = []
    review_at = "2026-10-05T00:00:00Z"

    def fetch_review(org, repo, number, author, token, bots):
        calls.append(number)
        return review_at, True

    monkeypatch.setattr(GA, "_fetch_first_review", fetch_review)
    store = {}
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, max_review_prs=1,
                                pr_store=store, known_prs={"x": {"3": {"r": review_at, "v": 1}}})

    assert calls == [2]
    assert store["x"]["2"]["r"] == store["x"]["3"]["r"] == review_at
    assert "v" not in store["x"]["1"] and "v" not in store["x"]["4"]


def _run_reviews(monkeypatch, prs, results, known=None, cap=10):
    """One collection run. Returns (PR numbers looked up, stored records)."""
    monkeypatch.setattr(GA, "_fetch_github_commits", lambda *a, **kw: ([], False))
    monkeypatch.setattr(GA, "_fetch_github_prs", lambda *a, **kw: (prs, False))
    calls = []

    def fetch_review(org, repo, number, author, token, bots):
        calls.append(number)
        return results.get(number, (None, True))

    monkeypatch.setattr(GA, "_fetch_first_review", fetch_review)
    store = {}
    GA._aggregate_github_monthly(["x"], "apache", SINCE, None, max_review_prs=cap,
                                 pr_store=store, known_prs=known)
    return calls, store


def _open_pr(number, updated):
    return {"number": number, "created_at": "2026-10-01T00:00:00Z", "updated_at": updated,
            "state": "open"}


def test_unreviewed_open_prs_do_not_use_up_the_cap_again(monkeypatch):
    prs = [_open_pr(1, "2026-10-03T00:00:00Z"), _open_pr(2, "2026-10-02T00:00:00Z")]
    calls, store = _run_reviews(monkeypatch, prs, {}, cap=1)
    assert calls == [1]
    calls, store = _run_reviews(monkeypatch, prs, {}, known=store, cap=1)
    assert calls == [2]
    calls, store = _run_reviews(monkeypatch, prs, {}, known=store, cap=1)
    assert calls == []
    assert store["x"]["1"]["v"] == store["x"]["2"]["v"] == 1


def test_updated_pr_is_looked_up_again(monkeypatch):
    _, store = _run_reviews(monkeypatch, [_open_pr(1, "2026-10-02T00:00:00Z")], {})
    review_at = "2026-10-04T00:00:00Z"
    calls, store = _run_reviews(monkeypatch, [_open_pr(1, review_at)], {1: (review_at, True)},
                                known=store)
    assert calls == [1]
    assert store["x"]["1"]["r"] == review_at and "u" not in store["x"]["1"]


def test_failed_lookup_is_retried_and_incomplete_one_waits_for_an_update(monkeypatch):
    prs = [_open_pr(1, "2026-10-02T00:00:00Z"), _open_pr(2, "2026-10-02T00:00:00Z")]
    results = {1: None, 2: (None, False)}
    _, store = _run_reviews(monkeypatch, prs, results)
    assert "v" not in store["x"]["1"] and "v" not in store["x"]["2"]
    calls, _ = _run_reviews(monkeypatch, prs, results, known=store)
    assert calls == [1]


@pytest.mark.parametrize("reviews, expected", [
    ([("copilot-pull-request-reviewer[bot]", "COMMENTED", 1), ("alice", "APPROVED", 2),
      ("bob", "COMMENTED", 3), ("carol", "APPROVED", 4)], ("2026-10-03T00:00:00Z", True)),
    ([("asfgit", "APPROVED", 1), ("project-bot", "COMMENTED", 2)], (None, True)),
    ([("asfgit", "COMMENTED", 1)] * 100, (None, False)),
])
def test_first_review_skips_the_author_and_bots(monkeypatch, reviews, expected):
    payload = [{"user": {"login": login}, "state": state,
                "submitted_at": f"2026-10-0{day}T00:00:00Z"} for login, state, day in reviews]
    request = httpx.Request("GET", "https://api.github.com")
    monkeypatch.setattr(GA.httpx, "get",
                        lambda *a, **kw: httpx.Response(200, json=payload, request=request))
    assert GA._fetch_first_review("apache", "x", 1, "alice") == expected


def test_stale_closures_use_the_closer_not_the_author(monkeypatch):
    closed = "2026-10-14T00:00:00Z"
    records = {str(i): {"c": "2026-08-01T00:00:00Z", "x": closed} for i in range(1, 8)}
    records["2"]["b"] = 1
    records["6"]["d"] = 1
    records["7"]["m"] = closed
    actors = {"1": "stale[bot]", "2": "alice", "3": "github-actions[bot]", "4": "github-actions[bot]", "5": None}

    def get(url, **kwargs):
        number = url.split("/issues/")[1]
        payload = {"closed_at": closed, "closed_by": {"login": actors[number]},
                   "labels": [{"name": "Stale"}] if number in ("2", "3") else []}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(GA.httpx, "get", get)
    monkeypatch.setattr(GA.CACHE, "twelve_months_ago_str", lambda: "2026-01")
    GA._collect_closures("apache", "x", records, None, {})
    assert [rec.get("s") for rec in records.values()] == [1, 0, 1, 0, None, None, None]


def test_closure_budget_backfills_unknowns_and_retries_failures(monkeypatch):
    records = {"1": {"x": "2026-10-01T00:00:00Z"}, "2": {"x": "2026-10-03T00:00:00Z"},
               "3": {"x": "2024-01-01T00:00:00Z"}}
    calls = []

    def get(url, **kwargs):
        number = url.rsplit("/", 1)[1]
        calls.append(number)
        if len(calls) == 1:
            raise httpx.ConnectError("offline")
        payload = {"closed_at": records[number]["x"], "closed_by": {"login": "alice"}}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(GA.httpx, "get", get)
    monkeypatch.setattr(GA.CACHE, "twelve_months_ago_str", lambda: "2026-01")
    for cap in (0, 1, 1, 1, 1):
        GA._collect_closures("apache", "x", records, None, {"data_sources": {"git": {"max_closure_prs": cap}}})
    assert calls == ["2", "2", "1"]
    assert records["1"]["s"] == records["2"]["s"] == 0


def test_cached_closer_belongs_to_one_closure(monkeypatch):
    closed = "2026-10-02T00:00:00Z"
    known = {"x": {str(n): {"x": closed, "s": 1} for n in (1, 2, 3)}}
    prs = [_open_pr(n, "2026-10-05T00:00:00Z") for n in (1, 2, 3)]
    prs[0].update(state="closed", closed_at=closed)
    prs[1].update(state="closed", closed_at="2026-10-05T00:00:00Z")
    _, store = _run_reviews(monkeypatch, prs, {}, known=known, cap=0)
    assert store["x"]["1"]["s"] == 1
    assert "s" not in store["x"]["2"]  # closed again
    assert "s" not in store["x"]["3"]  # reopened
