"""Offline ASF Jira searches and project cache behavior."""

import httpx
import pytest

from asfmetrics.collectors import jira


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(jira.cache, "twelve_months_ago_str", lambda: "2026-09")
    monkeypatch.setattr(jira.cache, "current_month_str", lambda: "2026-11")
    return {"output": {"json_dir": str(tmp_path)}, "project_overrides": {"cassandra": {"jira_key": "CASSANDRA"}}}


def test_collects_all_pages_by_event_month_and_reuses_cache(config, monkeypatch):
    issues = [
        {"fields": {"created": "2024-02-04T00:01:01.000+0000", "resolutiondate": "2026-09-08T00:00:00.000+0000"}},
        {"fields": {"created": "2026-09-30T23:30:00.000-0200", "resolutiondate": None}},
        {"fields": {"created": "2026-10-01T03:00:00.000+0000", "resolutiondate": "2026-11-02T01:00:00.000+0000"}},
    ]
    offsets = []

    def get(url, *, params, timeout):
        assert url == "https://issues.apache.org/jira/rest/api/2/search"
        assert 'project = "CASSANDRA"' in params["jql"]
        assert "resolutiondate" in params["jql"] and "created" in params["jql"]
        assert params["fields"] == "created,resolutiondate"
        start = params["startAt"]
        offsets.append(start)
        return httpx.Response(200, json={"total": 3, "issues": issues[start:start + 2]},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(jira.httpx, "get", get)
    assert jira.collect_jira_activity("other", config) is None
    result = jira.collect_jira_activity("cassandra", config)
    assert result["opened"] == {"2026-09": 0, "2026-10": 2, "2026-11": 0}
    assert result["resolved"] == {"2026-09": 1, "2026-10": 0, "2026-11": 1}
    assert jira.collect_jira_activity("cassandra", config) == result
    assert offsets == [0, 2]


def test_incomplete_refresh_preserves_last_good_snapshot(config, monkeypatch):
    def get(url, **kwargs):
        return httpx.Response(200, json={"total": 0, "issues": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(jira.httpx, "get", get)
    good = jira.collect_jira_activity("cassandra", config)
    assert good["status"] == "ok"

    def incomplete(url, **kwargs):
        return httpx.Response(200, json={"total": 12, "issues": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(jira.httpx, "get", incomplete)
    fallback = jira.collect_jira_activity("cassandra", config, force=True)
    assert fallback["status"] == "degraded" and fallback["opened"] == good["opened"]
    assert jira.collect_jira_activity("cassandra", config) == good


def test_failed_fetch_never_substitutes_another_projects_counts(config, monkeypatch):
    jira.cache.save_cache("cassandra", {"key": "OLD", "opened": {"2026-09": 99}}, config, "jira")

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(jira.httpx, "get", unavailable)
    assert jira.collect_jira_activity("cassandra", config) == {"key": "CASSANDRA", "status": "degraded"}
