"""A failed fetch must not be recorded as a good fetch (no same-day skip)."""

from datetime import UTC, datetime

import httpx
import pytest

from asfmetrics.collectors import cache as CACHE
from asfmetrics.collectors import git_activity as GA
from asfmetrics.collectors import mailing_lists as ML

TODAY = datetime.now(UTC).strftime("%Y-%m-%d")
OLD = "2020-01-01"


@pytest.fixture
def config(tmp_path):
    return {"output": {"json_dir": str(tmp_path / "data")}}


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(GA, "_check_rate_limit", lambda: None)
    monkeypatch.setattr(GA, "_update_rate_limit", lambda resp: None)


# --- git: fetchers report errors -----------------------------------------

def test_fetch_commits_reports_errors(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(GA.httpx, "get", boom)
    errors = []
    commits, _ = GA._fetch_github_commits(
        "apache", "x", datetime(2025, 1, 1, tzinfo=UTC), errors=errors)
    assert commits == []
    assert len(errors) == 1 and "apache/x" in errors[0]


def test_fetch_prs_reports_errors(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(GA.httpx, "get", boom)
    errors = []
    GA._fetch_github_prs("apache", "x", datetime(2025, 1, 1, tzinfo=UTC), errors=errors)
    # One error for each of the two passes (open, then closed).
    assert len(errors) == 2


def test_fetchers_work_without_errors_list(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(GA.httpx, "get", boom)
    assert GA._fetch_github_commits("a", "x", datetime(2025, 1, 1, tzinfo=UTC)) == ([], False)


# --- git: cache date handling --------------------------------------------

def _fake_aggregate(per_repo, error_msgs):
    def fake(repos, org, since, token, **kw):
        if kw.get("errors") is not None:
            kw["errors"].extend(error_msgs)
        return per_repo, {}
    return fake


def _git(config, **kw):
    return GA.collect_github_activity("proj", ["r1"], "apache", None, config, **kw)


def test_git_full_fetch_success_records_today(monkeypatch, config):
    monkeypatch.setattr(GA, "_aggregate_github_monthly",
                        _fake_aggregate({"r1": {"2026-10": {"commits": 1}}}, []))
    _git(config)
    cache = CACHE.load_cache("proj", config, "git")
    assert cache["_fetched_at"] == TODAY


def test_git_full_fetch_failure_is_not_marked_fresh(monkeypatch, config):
    monkeypatch.setattr(GA, "_aggregate_github_monthly",
                        _fake_aggregate({}, ["apache/r1 commits page 1: down"]))
    _git(config)
    cache = CACHE.load_cache("proj", config, "git")
    assert cache["_fetched_at"] == ""
    assert CACHE.cache_is_current(cache) is False


def test_git_failed_fetch_is_retried_same_day(monkeypatch, config):
    calls = []
    failing = _fake_aggregate({}, ["apache/r1 commits page 1: down"])

    def counting(*a, **k):
        calls.append(1)
        return failing(*a, **k)

    monkeypatch.setattr(GA, "_aggregate_github_monthly", counting)
    _git(config)
    _git(config)
    assert len(calls) == 2


def test_git_refresh_failure_keeps_old_date(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": GA.SCHEMA_VERSION,
        "_fetched_at": OLD, "repos_data": {"r1": {"2026-09": {"commits": 5}}},
    }, config, "git")
    monkeypatch.setattr(GA, "_aggregate_github_monthly",
                        _fake_aggregate({}, ["apache/r1 PRs page 1: down"]))
    _git(config)
    cache = CACHE.load_cache("proj", config, "git")
    assert cache["_fetched_at"] == OLD
    assert cache["repos_data"]["r1"]["2026-09"]["commits"] == 5


def test_git_refresh_success_updates_date(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": GA.SCHEMA_VERSION,
        "_fetched_at": OLD, "repos_data": {"r1": {"2026-09": {"commits": 5}}},
    }, config, "git")
    monkeypatch.setattr(GA, "_aggregate_github_monthly",
                        _fake_aggregate({"r1": {"2026-10": {"commits": 2}}}, []))
    _git(config)
    cache = CACHE.load_cache("proj", config, "git")
    assert cache["_fetched_at"] == TODAY
    assert set(cache["repos_data"]["r1"]) == {"2026-09", "2026-10"}


# --- mailing lists -------------------------------------------------------

def _ml_cache(config, lists):
    CACHE.save_cache("proj", {
        "_schema": ML.SCHEMA_VERSION,
        "_fetched_at": OLD, "_project": "proj", "_domain": "proj.apache.org",
        "lists": {
            f"{n}@proj.apache.org": {
                "list_name": n, "list_id": f"{n}@proj.apache.org",
                "messages": 1, "participants": 1, "threads": 1,
                "active_months": {"2026-09": 1}, "participants_by_month": {"2026-09": 1},
            } for n in lists
        },
    }, config, "mailing_lists")


def _run_ml(config):
    return ML.collect_mailing_list_stats("proj", config)


def _patch_ml(monkeypatch, replies):
    """replies: {list_name: (stats, ok)}."""
    monkeypatch.setattr(ML, "_fetch_current_month_stats_checked",
                        lambda name, domain, base_url=None: replies[name])
    monkeypatch.setattr(ML, "_request_list_stats", lambda name, *a: replies[name])
    monkeypatch.setattr(ML, "discover_lists", lambda base_url: {"proj.apache.org": dict.fromkeys(replies, 1)})
    monkeypatch.setattr(ML, "_participants_by_month_hybrid", lambda *a, **k: {})
    monkeypatch.setattr(ML, "_backfill_missing_participants", lambda *a, **k: 0)


def _good(month="2026-10"):
    return {"hits": 3, "active_months": {month: 3}, "emails": [], "numparts": 2,
            "no_threads": 1}


def test_ml_refresh_success_updates_date(monkeypatch, config):
    _ml_cache(config, ["dev"])
    _patch_ml(monkeypatch, {"dev": (_good(), True)})
    _run_ml(config)
    assert CACHE.load_cache("proj", config, "mailing_lists")["_fetched_at"] == TODAY


def test_ml_one_failed_list_keeps_old_date_but_saves_good_one(monkeypatch, config):
    _ml_cache(config, ["dev", "users"])
    _patch_ml(monkeypatch, {"dev": (_good(), True), "users": (None, False)})
    _run_ml(config)
    cache = CACHE.load_cache("proj", config, "mailing_lists")
    assert cache["_fetched_at"] == OLD
    assert cache["lists"]["dev@proj.apache.org"]["active_months"]["2026-10"] == 3


def test_ml_all_failed_keeps_old_date(monkeypatch, config):
    _ml_cache(config, ["dev"])
    _patch_ml(monkeypatch, {"dev": (None, False)})
    _run_ml(config)
    assert CACHE.load_cache("proj", config, "mailing_lists")["_fetched_at"] == OLD


def test_ml_quiet_list_is_not_a_failure(monkeypatch, config):
    _ml_cache(config, ["dev"])
    _patch_ml(monkeypatch, {"dev": (None, True)})
    _run_ml(config)
    assert CACHE.load_cache("proj", config, "mailing_lists")["_fetched_at"] == TODAY


# --- mailing lists: request helper ---------------------------------------

class _Resp:
    def __init__(self, data=None, bad=False):
        self._d, self._bad = data, bad

    def raise_for_status(self):
        if self._bad:
            raise httpx.HTTPStatusError("500", request=None, response=None)

    def json(self):
        return self._d


def test_request_list_stats_distinguishes_failure_from_quiet(monkeypatch):
    monkeypatch.setattr(ML.httpx, "post", lambda *a, **k: _Resp({"hits": 0}))
    assert ML._request_list_stats("dev", "x") == (None, True)

    monkeypatch.setattr(ML.httpx, "post", lambda *a, **k: _Resp(bad=True))
    assert ML._request_list_stats("dev", "x") == (None, False)

    monkeypatch.setattr(ML.httpx, "post", lambda *a, **k: _Resp({"hits": 4}))
    assert ML._request_list_stats("dev", "x") == ({"hits": 4}, True)
