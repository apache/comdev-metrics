"""Tests for pagination caps / truncation flags in collectors/git_activity.py."""

from datetime import UTC, datetime

import pytest

from asfmetrics.collectors import git_activity as GA


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _commit(i):
    return {
        "commit": {"author": {"date": "2026-10-01T00:00:00Z", "name": f"n{i}"}},
        "author": {"login": f"user{i}"},
    }


def _pr(i, created="2026-10-01T00:00:00Z", updated=None):
    return {
        "number": i, "created_at": created, "updated_at": updated or created,
        "merged_at": None, "closed_at": None, "state": "open",
    }


def _pager(total, make):
    """Fake httpx.get serving `total` items, PER_PAGE per page."""
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        page = params["page"]
        calls.append(page)
        start = (page - 1) * GA.PER_PAGE
        return FakeResp([make(i) for i in range(start, min(start + GA.PER_PAGE, total))])

    return fake_get, calls


SINCE = datetime(2025, 11, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch):
    monkeypatch.setattr(GA, "_check_rate_limit", lambda: None)
    monkeypatch.setattr(GA, "_update_rate_limit", lambda resp: None)


def test_commits_under_cap_not_truncated(monkeypatch):
    fake, calls = _pager(250, _commit)
    monkeypatch.setattr(GA.httpx, "get", fake)
    commits, truncated = GA._fetch_github_commits("apache", "x", SINCE, max_pages=5)
    assert len(commits) == 250
    assert truncated is False
    assert calls == [1, 2, 3]


def test_commits_exact_multiple_not_truncated(monkeypatch):
    fake, _ = _pager(300, _commit)
    monkeypatch.setattr(GA.httpx, "get", fake)
    commits, truncated = GA._fetch_github_commits("apache", "x", SINCE, max_pages=5)
    assert len(commits) == 300
    assert truncated is False


def test_commits_cap_sets_truncated(monkeypatch):
    fake, calls = _pager(1000, _commit)
    monkeypatch.setattr(GA.httpx, "get", fake)
    commits, truncated = GA._fetch_github_commits("apache", "x", SINCE, max_pages=3)
    assert len(commits) == 300
    assert truncated is True
    assert calls == [1, 2, 3]


def test_commits_unlimited(monkeypatch):
    fake, _ = _pager(1000, _commit)
    monkeypatch.setattr(GA.httpx, "get", fake)
    commits, truncated = GA._fetch_github_commits("apache", "x", SINCE, max_pages=0)
    assert len(commits) == 1000
    assert truncated is False


def _pr_server(open_total, closed_total, closed_updated="2026-10-01T00:00:00Z"):
    """Fake httpx.get for pulls: separate open and closed lists, PER_PAGE per page.

    Closed PR numbers start at 100000 so the two lists never share a number.
    """
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        page, state = params["page"], params["state"]
        calls.append((state, page))
        if state == "open":
            total, make = open_total, lambda i: _pr(i)
        else:
            total, make = closed_total, lambda i: _pr(100000 + i, updated=closed_updated)
        start = (page - 1) * GA.PER_PAGE
        return FakeResp([make(i) for i in range(start, min(start + GA.PER_PAGE, total))])

    return fake_get, calls


def test_prs_cap_sets_truncated(monkeypatch):
    fake, _ = _pr_server(open_total=1000, closed_total=0)
    monkeypatch.setattr(GA.httpx, "get", fake)
    prs, truncated = GA._fetch_github_prs("apache", "x", SINCE, max_pages=2)
    assert len(prs) == 200
    assert truncated is True


def test_prs_open_backlog_is_fetched_whatever_its_age(monkeypatch):
    fake, calls = _pr_server(open_total=3, closed_total=0)
    monkeypatch.setattr(GA.httpx, "get", fake)
    prs, truncated = GA._fetch_github_prs("apache", "x", SINCE, max_pages=2)
    assert len(prs) == 3
    assert truncated is False
    assert ("open", 1) in calls


def test_prs_closed_pass_stops_at_window(monkeypatch):
    fake, calls = _pr_server(open_total=0, closed_total=1000, closed_updated="2020-01-01T00:00:00Z")
    monkeypatch.setattr(GA.httpx, "get", fake)
    prs, truncated = GA._fetch_github_prs("apache", "x", SINCE, max_pages=2)
    assert prs == []
    assert truncated is False
    assert [c for c in calls if c[0] == "closed"] == [("closed", 1)]


def test_prs_closed_pass_keeps_recently_updated(monkeypatch):
    fake, _ = _pr_server(open_total=0, closed_total=150)
    monkeypatch.setattr(GA.httpx, "get", fake)
    prs, _ = GA._fetch_github_prs("apache", "x", SINCE, max_pages=5)
    assert len(prs) == 150


def test_prs_seen_in_both_passes_are_kept_once(monkeypatch):
    def fake_get(url, headers=None, params=None, timeout=None):
        return FakeResp([_pr(7)] if params["page"] == 1 else [])

    monkeypatch.setattr(GA.httpx, "get", fake_get)
    prs, _ = GA._fetch_github_prs("apache", "x", SINCE)
    assert [p["number"] for p in prs] == [7]


def test_page_caps_from_config():
    assert GA._page_caps({}) == (GA.DEFAULT_MAX_COMMIT_PAGES, GA.DEFAULT_MAX_PR_PAGES)
    cfg = {"data_sources": {"git": {"max_commit_pages": 0, "max_pr_pages": 100}}}
    assert GA._page_caps(cfg) == (0, 100)


def test_result_carries_truncation_flag():
    cache = {
        "repos_data": {"x": {"2099-01": {"commits": 3, "committers": 1, "committer_list": ["a"],
                                         "prs_opened": 1, "prs_merged": 0, "prs_closed": 0}}},
        "_truncated": {"x": ["commits"]},
    }
    result = GA._build_result_from_cache("p", "github", cache, org="apache", repos=["x"])
    assert result["truncated"] is True
    assert result["truncated_repos"] == {"x": ["commits"]}


def test_result_not_truncated_by_default():
    result = GA._build_result_from_cache("p", "github", {"repos_data": {}}, org="apache", repos=[])
    assert result["truncated"] is False
    assert "truncated_repos" not in result
