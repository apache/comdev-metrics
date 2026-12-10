"""Mailing list cache layout: schema rebuild and reply numbers."""

from datetime import UTC, datetime

import pytest

from asfmetrics.collectors import cache as CACHE
from asfmetrics.collectors import mailing_lists as ML

TODAY = datetime.now(UTC).strftime("%Y-%m-%d")
THIS_MONTH = CACHE.current_month_str()


@pytest.fixture
def config(tmp_path):
    return {"output": {"json_dir": str(tmp_path / "data")}}


def _epoch(day=3):
    y, m = int(THIS_MONTH[:4]), int(THIS_MONTH[5:])
    return int(datetime(y, m, day, 10, tzinfo=UTC).timestamp())


def _stats(with_reply=True):
    """A stats.json reply with one thread, answered or not."""
    t0 = _epoch()
    children = [{"tid": "b", "epoch": t0 + 3600, "subject": "Re: topic", "children": []}] if with_reply else []
    emails = [{"id": "a", "from": '"Ann Lee" <an...@x.org>', "epoch": t0}]
    if with_reply:
        emails.append({"id": "b", "from": '"Bo Chan" <bo...@x.org>', "epoch": t0 + 3600})
    return {
        "hits": len(emails), "numparts": len(emails), "no_threads": 1,
        "active_months": {THIS_MONTH: len(emails)},
        "emails": emails,
        "thread_struct": [{"tid": "a", "epoch": t0, "subject": "topic", "children": children}],
    }


@pytest.fixture(autouse=True)
def quiet_extras(monkeypatch):
    monkeypatch.setattr(ML, "_participants_by_month_hybrid", lambda *a, **k: {THIS_MONTH: 2})
    monkeypatch.setattr(ML, "_backfill_missing_participants", lambda *a, **k: 0)


def _old_cache(config):
    CACHE.save_cache("proj", {
        "_fetched_at": TODAY, "_project": "proj", "_domain": "proj.apache.org",
        "lists": {"dev@proj.apache.org": {
            "list_name": "dev", "list_id": "dev@proj.apache.org", "messages": 5,
            "participants": 1, "threads": 1,
            "active_months": {THIS_MONTH: 5}, "participants_by_month": {THIS_MONTH: 1},
        }},
    }, config, "mailing_lists")


# --- schema ---------------------------------------------------------------------

def test_old_layout_cache_is_rebuilt_even_when_fresh_by_date(monkeypatch, config):
    _old_cache(config)
    monkeypatch.setattr(ML, "discover_lists", lambda base_url: {"proj.apache.org": {"dev": 5}})
    monkeypatch.setattr(ML, "_request_list_stats", lambda *a, **k: (_stats(), True))
    result = ML.collect_mailing_list_stats("proj", config)
    assert result["active_lists"][0]["participants_by_month"] == {THIS_MONTH: 2}
    saved = CACHE.load_cache("proj", config, "mailing_lists")
    assert saved["_schema"] == ML.SCHEMA_VERSION


def test_old_layout_cache_survives_a_failed_request(monkeypatch, config):
    _old_cache(config)
    monkeypatch.setattr(ML, "discover_lists", lambda base_url: {"proj.apache.org": {"dev": 5}})
    monkeypatch.setattr(ML, "_request_list_stats", lambda *a, **k: (None, False))
    result = ML.collect_mailing_list_stats("proj", config)
    assert result["active_lists"][0]["messages"] == 5       # old data still served
    assert "_schema" not in CACHE.load_cache("proj", config, "mailing_lists")


def test_old_layout_cache_survives_failed_discovery(monkeypatch, config):
    _old_cache(config)
    monkeypatch.setattr(ML, "discover_lists", lambda base_url: {})
    monkeypatch.setattr(ML, "_request_list_stats",
                        lambda *a, **k: pytest.fail("must not rebuild blind"))
    result = ML.collect_mailing_list_stats("proj", config)
    assert result["active_lists"][0]["messages"] == 5
    assert "_schema" not in CACHE.load_cache("proj", config, "mailing_lists")


def test_current_layout_cache_is_not_refetched_same_day(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": ML.SCHEMA_VERSION, "_fetched_at": TODAY, "_domain": "proj.apache.org",
        "lists": {"dev@proj.apache.org": {
            "list_name": "dev", "messages": 1, "active_months": {THIS_MONTH: 1},
            "participants_by_month": {}, "replies_by_month": {},
        }},
    }, config, "mailing_lists")
    monkeypatch.setattr(ML, "_request_list_stats", lambda *a, **k: pytest.fail("no fetch"))
    ML.collect_mailing_list_stats("proj", config)


# --- reply numbers --------------------------------------------------------------

def test_full_fetch_records_replies(monkeypatch, config):
    monkeypatch.setattr(ML, "discover_lists", lambda base_url: {"proj.apache.org": {"dev": 5}})
    monkeypatch.setattr(ML, "_request_list_stats", lambda *a, **k: (_stats(), True))
    result = ML.collect_mailing_list_stats("proj", config)
    replies = result["active_lists"][0]["replies_by_month"][THIS_MONTH]
    assert replies["answered"] == 1 and replies["median_hours_to_reply"] == 1.0


def test_refresh_updates_current_month_and_keeps_older_months(monkeypatch, config):
    CACHE.save_cache("proj", {
        "_schema": ML.SCHEMA_VERSION, "_fetched_at": "2020-01-01",
        "_domain": "proj.apache.org",
        "lists": {"dev@proj.apache.org": {
            "list_name": "dev", "list_id": "dev@proj.apache.org", "messages": 1,
            "participants": 1, "threads": 1,
            "active_months": {"2025-01": 4, THIS_MONTH: 1},
            "participants_by_month": {},
            "replies_by_month": {
                "2025-01": {"threads": 4, "answered": 4, "unanswered": 0, "skipped": 0,
                            "median_hours_to_reply": 1.0},
                THIS_MONTH: {"threads": 1, "answered": 0, "unanswered": 1, "skipped": 0,
                             "median_hours_to_reply": None},
            },
        }},
    }, config, "mailing_lists")
    monkeypatch.setattr(ML, "_fetch_current_month_stats_checked",
                        lambda *a, **k: (_stats(with_reply=True), True))
    ML.collect_mailing_list_stats("proj", config)
    saved = CACHE.load_cache("proj", config, "mailing_lists")
    replies = saved["lists"]["dev@proj.apache.org"]["replies_by_month"]
    assert replies[THIS_MONTH]["answered"] == 1            # now answered
    assert replies["2025-01"]["threads"] == 4              # untouched


def test_refresh_does_not_take_older_months_from_a_two_month_fetch(monkeypatch, config):
    """A short fetch cuts off older threads, so its older months are not trusted."""
    CACHE.save_cache("proj", {
        "_schema": ML.SCHEMA_VERSION, "_fetched_at": "2020-01-01",
        "_domain": "proj.apache.org",
        "lists": {"dev@proj.apache.org": {
            "list_name": "dev", "list_id": "dev@proj.apache.org", "messages": 1,
            "participants": 1, "threads": 1, "active_months": {THIS_MONTH: 1},
            "participants_by_month": {},
            "replies_by_month": {"2025-01": {"threads": 9, "answered": 9, "unanswered": 0,
                                             "skipped": 0, "median_hours_to_reply": 2.0}},
        }},
    }, config, "mailing_lists")
    stats = _stats()
    old = {"tid": "z", "epoch": int(datetime(2025, 1, 5, tzinfo=UTC).timestamp()),
           "subject": "old topic", "children": []}
    stats["thread_struct"].append(old)
    stats["emails"].append({"id": "z", "from": '"Zed" <z...@x.org>', "epoch": old["epoch"]})
    monkeypatch.setattr(ML, "_fetch_current_month_stats_checked", lambda *a, **k: (stats, True))
    ML.collect_mailing_list_stats("proj", config)
    saved = CACHE.load_cache("proj", config, "mailing_lists")
    assert saved["lists"]["dev@proj.apache.org"]["replies_by_month"]["2025-01"]["threads"] == 9


def test_result_leaves_out_replies_older_than_the_window():
    cache = {"lists": {"dev@x": {
        "list_name": "dev", "active_months": {THIS_MONTH: 3},
        "replies_by_month": {"2001-01": {"threads": 1}, THIS_MONTH: {"threads": 2}},
    }}}
    result = ML._build_result_from_cache("p", "x", "12M", cache)
    assert list(result["active_lists"][0]["replies_by_month"]) == [THIS_MONTH]


def test_result_from_a_cache_without_replies_still_builds():
    cache = {"lists": {"dev@x": {"list_name": "dev", "active_months": {THIS_MONTH: 3}}}}
    result = ML._build_result_from_cache("p", "x", "12M", cache)
    assert result["active_lists"][0]["replies_by_month"] == {}


def test_failed_participant_backfill_marks_source_degraded(monkeypatch, config):
    y, m = int(THIS_MONTH[:4]), int(THIS_MONTH[5:])
    prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
    previous_month = f"{prev_y}-{prev_m:02d}"
    CACHE.save_cache("proj", {
        "_schema": ML.SCHEMA_VERSION, "_fetched_at": "2020-01-01",
        "_domain": "proj.apache.org",
        "lists": {"dev@proj.apache.org": {
            "list_name": "dev", "list_id": "dev@proj.apache.org", "messages": 4,
            "participants": 1, "threads": 1,
            "active_months": {previous_month: 4, THIS_MONTH: 1},
            "participants_by_month": {THIS_MONTH: 1}, "replies_by_month": {},
        }},
    }, config, "mailing_lists")
    monkeypatch.setattr(ML, "_fetch_current_month_stats_checked",
                        lambda *a, **k: (_stats(), True))
    monkeypatch.setattr(ML, "_participants_by_month_hybrid",
                        lambda *a, **k: {THIS_MONTH: 2})
    def failed_backfill(*args, failures=None, **kwargs):
        if failures is not None:
            failures.add(previous_month)
        return 0

    monkeypatch.setattr(ML, "_backfill_missing_participants", failed_backfill)
    result = ML.collect_mailing_list_stats("proj", config)
    assert result["source_status"]["status"] == "degraded"
