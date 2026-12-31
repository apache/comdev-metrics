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


REAL_HYBRID = ML._participants_by_month_hybrid


@pytest.fixture(autouse=True)
def quiet_extras(monkeypatch):
    monkeypatch.setattr(ML, "_pony_post", _Pony())  # no test may reach lists.apache.org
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


# --- whole-window totals ----------------------------------------------------------


class _Pony:
    """Answers like Pony Mail: a short window has fewer people and threads."""

    def __init__(self, lists=("dev",), fail=()):
        self.lists, self.fail, self.calls = lists, fail, []

    def __call__(self, url, payload):
        key = "preferences" if "preferences" in url else (payload["list"], payload["d"])
        self.calls.append(key)
        if key in self.fail:
            raise ML.httpx.ConnectError("down")
        if key == "preferences":
            body = {"lists": {"proj.apache.org": dict.fromkeys(self.lists, 1)}}
        else:
            short = payload["d"] == "lte=2M"
            body = {**_stats(), "numparts": 3 if short else 80, "no_threads": 2 if short else 200}
        return ML.httpx.Response(200, json=body, request=ML.httpx.Request("POST", url))


def _month_old_cache(config):
    _old_cache(config)
    cache = CACHE.load_cache("proj", config, "mailing_lists")
    cache.update(_schema=ML.SCHEMA_VERSION, _fetched_at="2020-01-01")
    cache["lists"]["dev@proj.apache.org"].update(participants=75, threads=190)
    CACHE.save_cache("proj", cache, config, "mailing_lists")


def _run_next_day(config):
    cache = CACHE.load_cache("proj", config, "mailing_lists")
    cache["_fetched_at"] = "2020-01-01"
    CACHE.save_cache("proj", cache, config, "mailing_lists")
    return ML.collect_mailing_list_stats("proj", config)


def test_refresh_keeps_totals_for_the_whole_window(monkeypatch, config):
    _month_old_cache(config)
    pony = _Pony()
    monkeypatch.setattr(ML, "_pony_post", pony)
    dev = ML.collect_mailing_list_stats("proj", config)["active_lists"][0]
    assert (dev["participants"], dev["threads"]) == (80, 200)

    pony.calls.clear()
    dev = _run_next_day(config)["active_lists"][0]
    assert (dev["participants"], dev["threads"]) == (80, 200)
    assert pony.calls == [("dev", "lte=2M")]  # the large request runs once a month


def test_failed_totals_request_keeps_old_totals_and_retries(monkeypatch, config):
    _month_old_cache(config)
    monkeypatch.setattr(ML, "_pony_post", _Pony(fail=[("dev", "lte=12M")]))
    result = ML.collect_mailing_list_stats("proj", config)
    dev = result["active_lists"][0]
    assert (dev["participants"], dev["threads"]) == (75, 190)
    assert result["source_status"]["status"] == "degraded"

    monkeypatch.setattr(ML, "_pony_post", _Pony())
    assert ML.collect_mailing_list_stats("proj", config)["active_lists"][0]["participants"] == 80


def test_refresh_keeps_participants_of_older_months(monkeypatch, config):
    """active_months lists every month, but a 2-month reply has only recent emails."""
    y, m = int(THIS_MONTH[:4]), int(THIS_MONTH[5:])
    older = f"{y - (m <= 5)}-{(m - 6) % 12 + 1:02d}"  # five months ago
    _month_old_cache(config)
    cache = CACHE.load_cache("proj", config, "mailing_lists")
    cache["lists"]["dev@proj.apache.org"].update(
        active_months={older: 9, THIS_MONTH: 1}, participants_by_month={older: 7, THIS_MONTH: 1})
    CACHE.save_cache("proj", cache, config, "mailing_lists")
    monkeypatch.setattr(ML, "_participants_by_month_hybrid", REAL_HYBRID)
    monkeypatch.setattr(ML, "_request_list_stats", lambda *a, **k: (
        {**_stats(), "active_months": {older: 9, THIS_MONTH: 2}}, True))
    dev = ML.collect_mailing_list_stats("proj", config)["active_lists"][0]
    assert dev["participants_by_month"][older] == 7
    assert dev["participants_by_month"][THIS_MONTH] > 0


# --- new lists ----------------------------------------------------------------------


def test_refresh_finds_lists_that_are_new(monkeypatch, config):
    _month_old_cache(config)
    monkeypatch.setattr(ML, "_pony_post", _Pony(["dev", "users"]))
    result = ML.collect_mailing_list_stats("proj", config)
    assert [x["list_name"] for x in result["active_lists"]] == ["dev", "users"]


def test_refresh_keeps_known_lists_when_discovery_fails(monkeypatch, config):
    _month_old_cache(config)
    monkeypatch.setattr(ML, "_pony_post", _Pony(["dev"], fail=["preferences"]))
    result = ML.collect_mailing_list_stats("proj", config)
    assert [x["list_name"] for x in result["active_lists"]] == ["dev"]
    assert result["source_status"]["status"] == "degraded"


def test_new_lists_are_looked_for_once_a_month(monkeypatch, config):
    _month_old_cache(config)
    pony = _Pony(["dev", "users"])
    monkeypatch.setattr(ML, "_pony_post", pony)
    ML.collect_mailing_list_stats("proj", config)
    pony.calls.clear()
    assert len(_run_next_day(config)["active_lists"]) == 2
    assert pony.calls == [("dev", "lte=2M"), ("users", "lte=2M")]


def test_failed_request_for_a_new_list_is_retried(monkeypatch, config):
    _month_old_cache(config)
    monkeypatch.setattr(ML, "_pony_post", _Pony(["dev", "users"], fail=[("users", "lte=13M")]))
    result = ML.collect_mailing_list_stats("proj", config)
    assert [x["list_name"] for x in result["active_lists"]] == ["dev"]
    assert result["source_status"]["status"] == "degraded"

    monkeypatch.setattr(ML, "_pony_post", _Pony(["dev", "users"]))
    assert len(ML.collect_mailing_list_stats("proj", config)["active_lists"]) == 2
