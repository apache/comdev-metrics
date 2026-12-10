"""Tests for the pure logic and API wrappers in the mailing list collector.

No network: httpx.post is replaced with a fake.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from datetime import UTC, datetime

import httpx
import pytest

from asfmetrics.collectors import mailing_lists as ML


def _epoch(year, month, day=15):
    return int(datetime(year, month, day, tzinfo=UTC).timestamp())


class FakeResponse:
    def __init__(self, data=None, error=None, bad_json=False):
        self._data, self._error, self._bad_json = data, error, bad_json

    def raise_for_status(self):
        if self._error:
            raise self._error

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._data


def _patch_post(monkeypatch, response):
    """Replace httpx.post; return the list of (url, json) calls it receives."""
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(ML.httpx, "post", fake_post)
    return calls


# --- _widen_timespan_one_month -------------------------------------------

@pytest.mark.parametrize("given,expected", [
    ("12M", "13M"),
    ("1M", "2M"),
    (" 6M ", "7M"),
    ("2Y", "2Y"),       # unexpected form: unchanged
    ("", ""),
    ("M", "M"),
])
def test_widen_timespan(given, expected):
    assert ML._widen_timespan_one_month(given) == expected


# --- _normalize_sender ---------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ('"Jane Doe" <Jane@Example.org>', "jane doe|jane@example.org"),
    ("jane@example.org", "jane@example.org"),
    ("<jane@example.org>", "jane@example.org"),
    ("Jane Doe", "jane doe"),
    ('"rbowen (via GitHub)" <git@apache.org>', "gh:rbowen"),
    ("rbowen (via github) <git@apache.org>", "gh:rbowen"),
    ('"Daniel Weeks via dev" <de...@iceberg.apache.org>', "via:daniel weeks"),
    ("Daniel Weeks via dev <dev@iceberg.apache.org>", "via:daniel weeks"),
    ("", None),
    (None, None),
    ("   ", None),
])
def test_normalize_sender(raw, expected):
    assert ML._normalize_sender(raw) == expected


def test_github_relay_ignores_shared_address():
    a = ML._normalize_sender('"alice (via GitHub)" <git@apache.org>')
    b = ML._normalize_sender('"bob (via GitHub)" <git@apache.org>')
    assert a != b


def test_list_rewritten_senders_are_different_people():
    """Everyone rewritten to the list's address must not count as one person."""
    a = ML._normalize_sender('"Ann Lee via dev" <de...@iceberg.apache.org>')
    b = ML._normalize_sender('"Bo Chan via dev" <de...@iceberg.apache.org>')
    assert a != b


def test_same_person_via_list_is_one_participant():
    a = ML._normalize_sender('"Ann Lee via dev" <de...@iceberg.apache.org>')
    b = ML._normalize_sender('"ANN LEE via dev" <de...@iceberg.apache.org>')
    assert a == b


def test_shortened_addresses_do_not_merge_different_people():
    """Pony Mail shortens addresses, so ch...@gmail.com can be two people."""
    a = ML._normalize_sender('"Chris Park" <ch...@gmail.com>')
    b = ML._normalize_sender('"Chuck Wu" <ch...@gmail.com>')
    assert a != b


def test_github_name_and_list_name_do_not_collide():
    a = ML._normalize_sender('"alice (via GitHub)" <git@apache.org>')
    b = ML._normalize_sender('"alice via dev" <dev@x.apache.org>')
    assert a != b


# --- _participants_by_month ----------------------------------------------

def test_participants_by_month_counts_distinct_senders():
    emails = [
        {"from": "a@x.org", "epoch": _epoch(2026, 5)},
        {"from": "A@x.org", "epoch": _epoch(2026, 5, 20)},   # same person
        {"from": "b@x.org", "epoch": _epoch(2026, 5)},
        {"from": "a@x.org", "epoch": _epoch(2026, 6)},
    ]
    assert ML._participants_by_month(emails) == {"2026-05": 2, "2026-06": 1}


def test_participants_by_month_skips_bad_entries():
    emails = [
        {"from": "a@x.org"},                              # no epoch
        {"from": "", "epoch": _epoch(2026, 5)},           # no sender
        {"epoch": _epoch(2026, 5)},                       # missing from
    ]
    assert ML._participants_by_month(emails) == {}


def test_participants_by_month_handles_none_and_empty():
    assert ML._participants_by_month(None) == {}
    assert ML._participants_by_month([]) == {}


def test_participants_by_month_counts_list_rewritten_senders_apart():
    """The dev@iceberg case: 3 people behind one rewritten list address."""
    shared = "de...@iceberg.apache.org"
    emails = [
        {"from": f'"Ann Lee via dev" <{shared}>', "epoch": _epoch(2026, 11)},
        {"from": f'"Bo Chan via dev" <{shared}>', "epoch": _epoch(2026, 11)},
        {"from": f'"Cy Diaz via dev" <{shared}>', "epoch": _epoch(2026, 11)},
        {"from": f'"Ann Lee via dev" <{shared}>', "epoch": _epoch(2026, 11, 20)},
        {"from": '"Dee Fox" <df...@gmail.com>', "epoch": _epoch(2026, 11)},
    ]
    assert ML._participants_by_month(emails) == {"2026-11": 4}


def test_participants_by_month_dedupes_github_and_plain_username():
    emails = [
        {"from": '"rbowen (via GitHub)" <git@apache.org>', "epoch": _epoch(2026, 5)},
        {"from": '"rbowen (via GitHub)" <git@apache.org>', "epoch": _epoch(2026, 5, 20)},
    ]
    assert ML._participants_by_month(emails) == {"2026-05": 1}


# --- _fetch_month_numparts -----------------------------------------------

def test_fetch_month_numparts_success_and_payload(monkeypatch):
    calls = _patch_post(monkeypatch, FakeResponse({"numparts": 42}))
    ML.reset_call_counter()
    assert ML._fetch_month_numparts("dev", "x.apache.org", "2026-05", "http://api/") == 42
    assert calls == [("http://api/stats.json",
                      {"list": "dev", "domain": "x.apache.org", "d": "2026-05"})]
    assert ML.get_call_counter() == 1


def test_fetch_month_numparts_missing_key_is_zero(monkeypatch):
    _patch_post(monkeypatch, FakeResponse({}))
    assert ML._fetch_month_numparts("dev", "x", "2026-05") == 0


@pytest.mark.parametrize("response", [
    httpx.ConnectError("down"),
    FakeResponse(error=httpx.HTTPStatusError("500", request=None, response=None)),
    FakeResponse(bad_json=True),
])
def test_fetch_month_numparts_failure_returns_none(monkeypatch, response):
    _patch_post(monkeypatch, response)
    assert ML._fetch_month_numparts("dev", "x", "2026-05") is None


def test_call_counter_reset(monkeypatch):
    _patch_post(monkeypatch, FakeResponse({"numparts": 1}))
    ML._fetch_month_numparts("dev", "x", "2026-05")
    ML.reset_call_counter()
    assert ML.get_call_counter() == 0


# --- _participants_by_month_hybrid ---------------------------------------

def test_hybrid_small_months_use_client_side_count(monkeypatch):
    monkeypatch.setattr(ML, "_fetch_month_numparts",
                        lambda *a, **k: pytest.fail("should not call API"))
    emails = [
        {"from": "a@x.org", "epoch": _epoch(2026, 5)},
        {"from": "b@x.org", "epoch": _epoch(2026, 5)},
    ]
    result = ML._participants_by_month_hybrid(
        "dev", "x", {"2026-05": 2, "2026-06": 0}, emails)
    assert result == {"2026-05": 2, "2026-06": 0}


def test_hybrid_big_month_uses_server_count(monkeypatch):
    monkeypatch.setattr(ML, "_fetch_month_numparts", lambda *a, **k: 77)
    big = ML.EMAILS_CAP_THRESHOLD + 1
    result = ML._participants_by_month_hybrid("dev", "x", {"2026-05": big}, [])
    assert result == {"2026-05": 77}


def test_hybrid_threshold_is_inclusive_for_client_side(monkeypatch):
    monkeypatch.setattr(ML, "_fetch_month_numparts",
                        lambda *a, **k: pytest.fail("should not call API"))
    at = ML.EMAILS_CAP_THRESHOLD
    ML._participants_by_month_hybrid("dev", "x", {"2026-05": at}, [])


def test_hybrid_falls_back_to_client_count_when_api_fails(monkeypatch):
    monkeypatch.setattr(ML, "_fetch_month_numparts", lambda *a, **k: None)
    big = ML.EMAILS_CAP_THRESHOLD + 1
    emails = [{"from": "a@x.org", "epoch": _epoch(2026, 5)}]
    result = ML._participants_by_month_hybrid("dev", "x", {"2026-05": big}, emails)
    assert result == {"2026-05": 1}


def test_hybrid_only_months_restricts_work(monkeypatch):
    monkeypatch.setattr(ML, "_fetch_month_numparts", lambda *a, **k: 5)
    big = ML.EMAILS_CAP_THRESHOLD + 1
    result = ML._participants_by_month_hybrid(
        "dev", "x", {"2026-04": big, "2026-05": big}, [], only_months={"2026-05"})
    assert result == {"2026-05": 5}


# --- discover_lists ------------------------------------------------------

def test_discover_lists_returns_lists(monkeypatch):
    lists = {"httpd.apache.org": {"dev": 10}}
    calls = _patch_post(monkeypatch, FakeResponse({"lists": lists}))
    assert ML.discover_lists("http://api/") == lists
    assert calls[0][0] == "http://api/preferences.json"


def test_discover_lists_failure_returns_empty(monkeypatch, capsys):
    _patch_post(monkeypatch, httpx.ConnectError("down"))
    assert ML.discover_lists() == {}
    assert "warning" in capsys.readouterr().out


def test_discover_lists_no_lists_key(monkeypatch):
    _patch_post(monkeypatch, FakeResponse({}))
    assert ML.discover_lists() == {}


# --- collect_list_stats --------------------------------------------------

def test_collect_list_stats_payload_and_result(monkeypatch):
    data = {"hits": 3, "numparts": 2}
    calls = _patch_post(monkeypatch, FakeResponse(data))
    assert ML.collect_list_stats("dev", "x.apache.org", "http://api/", "6M") == data
    assert calls[0][1] == {"list": "dev", "domain": "x.apache.org", "d": "lte=6M"}


def test_collect_list_stats_quick_flag(monkeypatch):
    calls = _patch_post(monkeypatch, FakeResponse({"hits": 1}))
    ML.collect_list_stats("dev", "x", quick=True)
    assert calls[0][1]["quick"] is True
    ML.collect_list_stats("dev", "x")
    assert "quick" not in calls[1][1]


def test_collect_list_stats_zero_hits_is_none(monkeypatch):
    _patch_post(monkeypatch, FakeResponse({"hits": 0}))
    assert ML.collect_list_stats("dev", "x") is None


def test_collect_list_stats_failure_is_none(monkeypatch):
    _patch_post(monkeypatch, httpx.ConnectError("down"))
    assert ML.collect_list_stats("dev", "x") is None


def test_current_month_fetch_uses_two_month_full_window(monkeypatch):
    calls = _patch_post(monkeypatch, FakeResponse({"hits": 1}))
    ML._fetch_current_month_stats("dev", "x")
    assert calls[0][1]["d"] == "lte=2M"
    assert "quick" not in calls[0][1]


def test_pony_mail_request_limit_is_shared_across_collectors(monkeypatch):
    lock = Lock()
    entered = Event()
    release = Event()
    workers = 8
    ready = Barrier(workers + 1)
    active = 0
    max_active = 0

    def post(url, **kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            if active == ML._MAX_CONCURRENCY:
                entered.set()
        try:
            assert release.wait(5)
            return FakeResponse({})
        finally:
            with lock:
                active -= 1

    def collect(index):
        ready.wait(5)
        if index % 2:
            ML.discover_lists()
        else:
            ML.collect_list_stats("dev", "example.apache.org")

    monkeypatch.setattr(ML.httpx, "post", post)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(collect, i) for i in range(workers)]
        try:
            ready.wait(5)
            assert entered.wait(5)
        finally:
            release.set()
        for future in futures:
            future.result()

    assert max_active == ML._MAX_CONCURRENCY
