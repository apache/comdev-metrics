"""Cache layout for the community metrics: refresh start, schema, PR records."""

from datetime import UTC, datetime

import pytest

from asfmetrics.collectors import cache as CACHE
from asfmetrics.collectors import git_activity as GA

TODAY = datetime.now(UTC).strftime("%Y-%m-%d")
THIS_MONTH = CACHE.current_month_str()


@pytest.fixture
def config(tmp_path):
    return {"output": {"json_dir": str(tmp_path / "data")}}


# --- where a refresh starts ----------------------------------------------

def test_refresh_starts_at_first_of_the_month():
    since = GA._refresh_since("2026-12-05")
    assert since == datetime(2026, 12, 1, tzinfo=UTC)


def test_refresh_since_first_day_is_unchanged():
    assert GA._refresh_since("2026-12-01") == datetime(2026, 12, 1, tzinfo=UTC)


def test_refresh_does_not_leave_the_month_half_counted(monkeypatch, config):
    """A refresh on Dec 20 must not replace December with only Dec 20 onward."""
    CACHE.save_cache("proj", {
        "_schema": GA.SCHEMA_VERSION, "_fetched_at": "2026-12-05",
        "repos_data": {"r": {"2026-12": {"commits": 10}}},
    }, config, "git")
    seen = {}

    def fake_aggregate(repos, org, since, token, **kw):
        seen["since"] = since
        return {}, {}

    monkeypatch.setattr(GA, "_aggregate_github_monthly", fake_aggregate)
    GA.collect_github_activity("proj", ["r"], "apache", None, config)
    assert seen["since"] == datetime(2026, 12, 1, tzinfo=UTC)


# --- schema ----------------------------------------------------------------

def test_cache_usable_checks_schema():
    assert GA._cache_usable({"_schema": GA.SCHEMA_VERSION}) is True
    assert GA._cache_usable({"_schema": GA.SCHEMA_VERSION + 1}) is True
    assert GA._cache_usable({}) is False           # no marker: the old layout
    assert GA._cache_usable({"_schema": 1}) is False
    assert GA._cache_usable(None) is False


def _old_cache():
    return {
        "_fetched_at": TODAY,       # fresh by date, but the old layout
        "_project": "proj", "_vcs": "github", "_org": "apache", "_repos": ["r"],
        "repos_data": {"r": {THIS_MONTH: {
            "commits": 4, "committers": 1, "committer_list": ["alice"],
            "prs_opened": 2, "prs_merged": 1, "prs_closed": 0,
        }}},
    }


def test_old_layout_cache_is_rebuilt_even_when_fresh_by_date(monkeypatch, config):
    CACHE.save_cache("proj", _old_cache(), config, "git")
    calls = []

    def fake_aggregate(repos, org, since, token, **kw):
        calls.append(since)
        kw["pr_store"]["r"] = {"1": {"c": f"{THIS_MONTH}-01T00:00:00Z"}}
        return {"r": {THIS_MONTH: {"commits": 9, "committers": 2,
                                   "committer_list": ["a", "b"],
                                   "author_commits": {"a": 5, "b": 4}}}}, {}

    monkeypatch.setattr(GA, "_aggregate_github_monthly", fake_aggregate)
    result = GA.collect_github_activity("proj", ["r"], "apache", None, config)
    assert len(calls) == 1
    assert result["totals"]["commits"] == 9
    saved = CACHE.load_cache("proj", config, "git")
    assert saved["_schema"] == GA.SCHEMA_VERSION
    assert "1" in saved["prs"]["r"]


def test_old_layout_cache_survives_a_failed_rebuild(monkeypatch, config):
    CACHE.save_cache("proj", _old_cache(), config, "git")

    def failing(repos, org, since, token, **kw):
        kw["errors"].append("apache/r commits page 1: down")
        return {}, {}

    monkeypatch.setattr(GA, "_aggregate_github_monthly", failing)
    result = GA.collect_github_activity("proj", ["r"], "apache", None, config)
    assert result["totals"]["commits"] == 4           # old data still served
    saved = CACHE.load_cache("proj", config, "git")
    assert "_schema" not in saved                     # and not overwritten


def test_current_layout_cache_is_not_refetched_same_day(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": GA.SCHEMA_VERSION, "_fetched_at": TODAY, "_repos": ["r"],
        "repos_data": {"r": {THIS_MONTH: {"commits": 1, "committers": 1,
                                          "committer_list": ["a"]}}},
        "prs": {},
    }, config, "git")
    monkeypatch.setattr(GA, "_aggregate_github_monthly",
                        lambda *a, **k: pytest.fail("should not fetch"))
    GA.collect_github_activity("proj", ["r"], "apache", None, config)


# --- PR records survive a refresh --------------------------------------------

def test_refresh_updates_a_pr_that_changed_state(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": GA.SCHEMA_VERSION, "_fetched_at": "2026-12-05", "_repos": ["r"],
        "repos_data": {"r": {THIS_MONTH: {"commits": 1, "committers": 1,
                                          "committer_list": ["a"]}}},
        "prs": {"r": {"7": {"c": "2026-10-01T00:00:00Z"},        # was open
                      "8": {"c": "2026-10-02T00:00:00Z"}}},      # untouched
    }, config, "git")

    def fake_aggregate(repos, org, since, token, **kw):
        kw["pr_store"]["r"] = {"7": {"c": "2026-10-01T00:00:00Z",
                                     "m": "2026-12-08T00:00:00Z",
                                     "x": "2026-12-08T00:00:00Z"}}
        return {}, {}

    monkeypatch.setattr(GA, "_aggregate_github_monthly", fake_aggregate)
    GA.collect_github_activity("proj", ["r"], "apache", None, config)
    prs = CACHE.load_cache("proj", config, "git")["prs"]["r"]
    assert prs["7"]["m"] == "2026-12-08T00:00:00Z"
    assert prs["8"] == {"c": "2026-10-02T00:00:00Z"}


# --- result building ---------------------------------------------------------

def _cache_with_prs():
    return {
        "_schema": GA.SCHEMA_VERSION,
        "repos_data": {"r": {THIS_MONTH: {
            "commits": 3, "committers": 1, "committer_list": ["alice"],
            "author_commits": {"alice": 3},
            # a stale monthly count that must be ignored once PR records exist
            "prs_opened": 99,
        }}},
        "prs": {"r": {
            "1": {"c": f"{THIS_MONTH}-01T00:00:00Z"},
            "2": {"c": f"{THIS_MONTH}-01T00:00:00Z", "d": 1},
        }},
    }


def test_result_takes_pr_counts_from_records():
    result = GA._build_result_from_cache("p", "github", _cache_with_prs(),
                                         org="apache", repos=["r"])
    monthly = result["active_repos"][0]["monthly"][THIS_MONTH]
    assert monthly["prs_opened"] == 1
    assert result["totals"]["prs_opened"] == 1
    assert result["excluded"]["draft_prs"] == 1


def test_result_has_community_block():
    result = GA._build_result_from_cache("p", "github", _cache_with_prs(),
                                         org="apache", repos=["r"])
    comm = result["community"]
    assert comm["months"][-1] == THIS_MONTH
    assert comm["contributors"]["active"][THIS_MONTH] == 1
    assert comm["pull_requests"]["open_at_end"][THIS_MONTH] == 1


def test_pr_only_repo_is_kept_in_result_and_community():
    cache = {
        "_schema": GA.SCHEMA_VERSION,
        "_repos": ["r"],
        "repos_data": {"r": {}},
        "prs": {"r": {
            "1": {"c": f"{THIS_MONTH}-01T00:00:00Z"},
        }},
    }
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["r"])
    assert [repo["repo_name"] for repo in result["active_repos"]] == ["r"]
    assert result["totals"]["commits"] == 0
    assert result["totals"]["prs_opened"] == 1
    assert result["community"]["pull_requests"]["open_at_end"][THIS_MONTH] == 1


def test_result_does_not_leak_author_counts_into_monthly_output():
    result = GA._build_result_from_cache("p", "github", _cache_with_prs(),
                                         org="apache", repos=["r"])
    monthly = result["active_repos"][0]["monthly"][THIS_MONTH]
    assert "author_commits" not in monthly and "committer_list" not in monthly


def test_older_cache_without_pr_records_still_builds():
    cache = {"repos_data": {"r": {THIS_MONTH: {
        "commits": 2, "committers": 1, "committer_list": ["a"],
        "prs_opened": 5, "prs_merged": 2, "prs_closed": 1,
    }}}}
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["r"])
    assert result["totals"]["prs_opened"] == 5
    assert "pull_requests" not in result["community"]


def test_svn_result_has_community_block_without_prs():
    cache = {"repos_data": {"trunk": {THIS_MONTH: {
        "commits": 2, "committers": 1, "committer_list": ["a"],
        "author_commits": {"a": 2}}}}}
    result = GA._build_result_from_cache("p", "svn", cache, svn_url="http://x")
    assert result["community"]["contributors"]["active"][THIS_MONTH] == 1
    assert "pull_requests" not in result["community"]


def test_svn_aggregate_keeps_author_counts(monkeypatch):
    xml = (
        '<log>'
        '<logentry revision="1"><author>alice</author><date>2026-10-03T10:00:00Z</date></logentry>'
        '<logentry revision="2"><author>alice</author><date>2026-10-04T10:00:00Z</date></logentry>'
        '<logentry revision="3"><author>bob</author><date>2026-10-05T10:00:00Z</date></logentry>'
        '</log>'
    )

    class Done:
        returncode, stdout, stderr = 0, xml, ""

    monkeypatch.setattr(GA.subprocess, "run", lambda *a, **k: Done())
    out = GA._aggregate_svn_monthly("http://svn/x/trunk", datetime(2026, 1, 1, tzinfo=UTC), "x")
    assert out["trunk"]["2026-10"]["author_commits"] == {"alice": 2, "bob": 1}


def test_svn_failed_rebuild_keeps_old_cache(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_fetched_at": TODAY, "_svn_url": "http://x",
        "repos_data": {"trunk": {THIS_MONTH: {"commits": 6, "committers": 1,
                                              "committer_list": ["a"]}}},
    }, config, "git")
    monkeypatch.setattr(GA, "_aggregate_svn_monthly", lambda *a, **k: None)
    result = GA.collect_svn_activity("proj", "http://x", config)
    assert result["totals"]["commits"] == 6
    assert "_schema" not in CACHE.load_cache("proj", config, "git")


def test_no_github_repositories_are_not_applicable(config):
    result = GA.collect_github_activity("proj", [], "apache", None, config)
    assert result["source_status"]["status"] == "n/a"
