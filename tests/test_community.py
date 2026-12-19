"""Tests for asfmetrics/community.py: contributor and pull request metrics."""

from datetime import UTC, datetime

import pytest

from asfmetrics import community as C

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


# --- time helpers --------------------------------------------------------

def test_month_range_crosses_year():
    assert C.month_range("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]


def test_month_range_single_and_empty():
    assert C.month_range("2026-05", "2026-05") == ["2026-05"]
    assert C.month_range("2026-06", "2026-05") == []


def test_month_end_is_start_of_next_month():
    assert C.month_end("2026-10", NOW) == datetime(2026, 11, 1, tzinfo=UTC)
    assert C.month_end("2026-12", NOW) == NOW  # still running: ends now
    assert C.month_end("2025-12", NOW) == datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("value,ok", [
    ("2026-10-01T00:00:00Z", True), ("2026-10-01T00:00:00+00:00", True),
    ("2026-10-01T00:00:00", False), ("", False), (None, False), ("garbage", False),
])
def test_parse_time(value, ok):
    assert (C.parse_time(value) is not None) is ok


# --- absence factor and concentration ------------------------------------

def test_absence_factor():
    assert C.absence_factor({"a": 90, "b": 5, "c": 5}) == 1
    assert C.absence_factor({"a": 25, "b": 25, "c": 25, "d": 25}) == 2
    assert C.absence_factor({"a": 1}) == 1


def test_absence_factor_reaches_exactly_half():
    assert C.absence_factor({"a": 50, "b": 50}) == 1


def test_absence_factor_no_commits():
    assert C.absence_factor({}) is None
    assert C.absence_factor({"a": 0}) is None


def test_concentration_even_split_is_one_over_n():
    assert C.concentration({"a": 5, "b": 5, "c": 5, "d": 5}) == pytest.approx(0.25)


def test_concentration_one_person_is_one():
    assert C.concentration({"a": 40}) == pytest.approx(1.0)


def test_concentration_no_commits():
    assert C.concentration({}) is None


# --- contributor metrics -------------------------------------------------

def _repo(**months):
    """Build a repo's monthly data: _repo(m2026_10={"alice": 3}) style via dict keys."""
    return {m.replace("m", "").replace("_", "-"): {
        "commits": sum(c.values()), "author_commits": c, "committer_list": sorted(c),
    } for m, c in months.items()}


MONTHS = ["2026-08", "2026-09", "2026-10"]


def test_active_and_new_contributors():
    data = {"r": _repo(m2026_08={"alice": 4}, m2026_09={"alice": 1, "bob": 2},
                       m2026_10={"alice": 1, "bob": 1, "carol": 1})}
    out = C.contributor_metrics(data, MONTHS)
    assert out["active"] == {"2026-08": 1, "2026-09": 2, "2026-10": 3}
    # First month of history is not counted: everyone would look new.
    assert out["new"] == {"2026-08": None, "2026-09": 1, "2026-10": 1}
    assert out["history_start"] == "2026-08"


def test_new_uses_history_older_than_the_window():
    data = {"r": _repo(m2025_01={"alice": 1}, m2026_09={"alice": 1, "bob": 1})}
    out = C.contributor_metrics(data, ["2026-09"])
    assert out["new"]["2026-09"] == 1      # bob only; alice was here in 2025
    assert out["history_start"] == "2025-01"


def test_returning_after_a_gap_is_not_new():
    data = {"r": _repo(m2026_08={"alice": 1}, m2026_09={"bob": 1}, m2026_10={"alice": 1})}
    out = C.contributor_metrics(data, MONTHS)
    assert out["new"]["2026-10"] == 0


def test_second_commit_counts_each_new_author_in_their_first_period():
    data = {
        "r1": _repo(m2025_03={"old": 1}, m2026_08={"old": 1, "bob": 1, "carol": 1},
                    m2026_09={"dave": 4, "eve": 1}, m2026_10={"carol": 2, "frank": 1}),
        "r2": _repo(m2026_08={"bob": 1}, m2026_11={"frank": 1}),
    }
    out = C.compute_community(data, None, "2026-08", "2026-10", NOW)
    # Bob's second commit was in a different repo, Carol's was after a gap.
    # Frank's second commit is beyond the end of this report.
    assert out["contributors"]["new"] == {"2026-08": 2, "2026-09": 2, "2026-10": 1}
    assert out["contributors"]["second_commit"] == {"2026-08": 2, "2026-09": 1, "2026-10": 0}
    assert out["quarterly"]["contributors"]["second_commit"] == {"2026-Q3": 3, "2026-Q4": 0}


def test_second_commit_withholds_incomplete_history():
    data = {"r": {
        **_repo(m2026_08={"alice": 2}),
        "2026-09": {"commits": 3, "committer_list": ["alice", "bob"]},
    }}
    out = C.compute_community(data, None, "2026-08", "2026-10", NOW)
    assert out["contributors"]["second_commit"] == {"2026-08": None, "2026-09": None, "2026-10": 0}
    assert out["quarterly"]["contributors"]["second_commit"]["2026-Q3"] is None


def test_same_author_in_two_repos_counts_once():
    data = {
        "r1": _repo(m2026_09={"alice": 2}),
        "r2": _repo(m2026_09={"alice": 3, "bob": 1}),
    }
    out = C.contributor_metrics(data, ["2026-09"])
    assert out["active"]["2026-09"] == 2
    assert out["concentration"]["2026-09"] == pytest.approx((5 / 6) ** 2 + (1 / 6) ** 2, abs=1e-3)


def test_sustained_and_absence_factor_over_window():
    data = {"r": _repo(
        m2026_08={"alice": 10, "bob": 2},
        m2026_09={"alice": 10, "bob": 2, "carol": 5},
        m2026_10={"alice": 10, "carol": 1},
    )}
    out = C.contributor_metrics(data, MONTHS)
    # alice 30, carol 6, bob 4: sustained = at least 5 commits = alice and carol
    assert out["sustained"] == 2
    assert out["absence_factor"] == 1   # alice alone is 30 of 40


def test_sustained_boundary_is_five():
    data = {"r": _repo(m2026_09={"a": 5, "b": 4})}
    assert C.contributor_metrics(data, ["2026-09"])["sustained"] == 1


def test_old_cache_without_counts_gives_names_but_no_counts():
    old = {"r": {"2026-09": {"commits": 3, "committer_list": ["alice", "bob"]}}}
    out = C.contributor_metrics(old, ["2026-09"])
    assert out["active"]["2026-09"] == 2
    assert out["concentration"]["2026-09"] is None
    assert out["sustained"] is None
    assert out["absence_factor"] is None


def test_mixed_old_and_new_months_withhold_window_numbers():
    data = {"r": {
        "2026-08": {"commits": 3, "committer_list": ["alice"]},
        **_repo(m2026_09={"alice": 9}),
    }}
    out = C.contributor_metrics(data, ["2026-08", "2026-09"])
    assert out["sustained"] is None and out["absence_factor"] is None
    assert out["concentration"]["2026-09"] == pytest.approx(1.0)


def test_quiet_month_has_zero_active_and_no_concentration():
    data = {"r": _repo(m2026_08={"alice": 1}, m2026_10={"alice": 1})}
    out = C.contributor_metrics(data, MONTHS)
    assert out["active"]["2026-09"] == 0
    assert out["concentration"]["2026-09"] is None


def test_no_data_at_all():
    out = C.contributor_metrics({}, MONTHS)
    assert out["active"] == {m: 0 for m in MONTHS}
    assert out["history_start"] is None
    assert out["sustained"] is None


# --- PR monthly counts ---------------------------------------------------

def test_pr_monthly_counts():
    prs = {
        "1": {"c": "2026-10-01T00:00:00Z", "m": "2026-11-02T00:00:00Z", "x": "2026-11-02T00:00:00Z"},
        "2": {"c": "2026-10-05T00:00:00Z", "x": "2026-10-20T00:00:00Z"},
        "3": {"c": "2026-10-06T00:00:00Z"},
        "4": {"c": "2026-10-07T00:00:00Z", "d": 1},
    }
    counts = C.pr_monthly_counts(prs)
    assert counts["2026-10"] == {"prs_opened": 3, "prs_merged": 0, "prs_closed": 1, "draft_prs": 1,
                                 "bot_prs_opened": 0, "bot_prs_merged": 0}
    assert counts["2026-11"]["prs_merged"] == 1       # counted when it merged
    assert counts["2026-11"]["prs_opened"] == 0


def test_pr_monthly_counts_split_out_the_bot_share():
    prs = {
        "1": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-02T00:00:00Z", "b": 1},   # bot, merged
        "2": {"c": "2026-10-03T00:00:00Z", "m": "2026-11-02T00:00:00Z"},           # person, merged later
        "3": {"c": "2026-10-04T00:00:00Z", "x": "2026-10-09T00:00:00Z", "b": 1},   # bot, closed
        "4": {"c": "2026-10-05T00:00:00Z", "b": 1},                                # bot, open
        "5": {"c": "2026-10-06T00:00:00Z", "d": 1, "b": 1},                        # draft: apart
    }
    counts = C.pr_monthly_counts(prs)
    oct_ = counts["2026-10"]
    # Bots are part of the PR counts, like any other author.
    assert oct_["prs_opened"] == 4 and oct_["prs_merged"] == 1 and oct_["prs_closed"] == 1
    # The bot share is counted on top.
    assert oct_["bot_prs_opened"] == 3 and oct_["bot_prs_merged"] == 1
    assert oct_["draft_prs"] == 1
    assert counts["2026-11"]["prs_merged"] == 1 and counts["2026-11"]["bot_prs_merged"] == 0


def test_bot_merge_is_counted_in_the_month_it_merged():
    prs = {"1": {"c": "2026-09-30T00:00:00Z", "m": "2026-10-01T00:00:00Z", "b": 1}}
    counts = C.pr_monthly_counts(prs)
    assert counts["2026-09"]["bot_prs_opened"] == 1 and counts["2026-09"]["bot_prs_merged"] == 0
    assert counts["2026-10"]["bot_prs_merged"] == 1 and counts["2026-10"]["bot_prs_opened"] == 0


def test_pr_monthly_counts_skips_records_without_a_date():
    assert C.pr_monthly_counts({"1": {}, "2": {"c": ""}}) == {}


# --- PR health -----------------------------------------------------------

def _pr(created, merged=None, closed=None, draft=False):
    rec = {"c": created}
    if merged:
        rec["m"] = merged
        rec["x"] = merged
    elif closed:
        rec["x"] = closed
    if draft:
        rec["d"] = 1
    return rec


def test_open_at_month_end_and_age():
    prs = {"r": {
        "1": _pr("2026-09-01T00:00:00Z"),                                # still open
        "2": _pr("2026-09-10T00:00:00Z", merged="2026-10-05T00:00:00Z"),  # closed in Oct
        "3": _pr("2026-10-20T00:00:00Z"),                                # opened in Oct
    }}
    out = C.pr_health_metrics(prs, ["2026-09", "2026-10"], NOW)
    assert out["open_at_end"] == {"2026-09": 2, "2026-10": 2}
    # End of September (Oct 1): PR 1 is 30 days old, PR 2 is 21 days old.
    assert out["median_open_age_days"]["2026-09"] == pytest.approx(25.5)
    # End of October (Nov 1): PR 1 is 61 days, PR 3 is 12 days.
    assert out["median_open_age_days"]["2026-10"] == pytest.approx(36.5)


def test_first_review_metrics_and_coverage():
    prs = {"r": {
        "1": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-01T10:00:00Z",
              "r": "2026-10-01T02:00:00Z", "v": 1},
        "2": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-03T00:00:00Z",
              "r": "2026-10-01T06:00:00Z", "v": 1},
        "3": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-02T00:00:00Z"},
    }}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert out["median_hours_to_first_review"]["2026-10"] == 4.0
    assert out["reviewed_n"]["2026-10"] == 2
    assert out["review_coverage"] == {"checked": 2, "eligible": 3}
    assert out["median_hours_to_first_review"]["2026-Q4"] == 4.0


def test_bad_review_before_creation_is_ignored():
    prs = {"r": {"1": {
        "c": "2026-10-02T00:00:00Z", "r": "2026-10-01T00:00:00Z", "v": 1,
    }}}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert out["median_hours_to_first_review"]["2026-10"] is None


def test_pr_open_exactly_at_month_end_counts_as_open():
    prs = {"r": {"1": _pr("2026-09-01T00:00:00Z", closed="2026-10-01T00:00:00Z")}}
    out = C.pr_health_metrics(prs, ["2026-09"], NOW)
    assert out["open_at_end"]["2026-09"] == 1


def test_stale_share_uses_28_day_boundary():
    prs = {"r": {
        "old": _pr("2026-10-04T00:00:00Z"),     # 28.0 days at Nov 1: stale
        "new": _pr("2026-10-05T00:00:00Z"),     # 27.0 days: not stale
    }}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert out["stale_share"]["2026-10"] == pytest.approx(0.5)
    assert out["stale_days"] == 28


def test_drafts_and_bad_dates_are_ignored():
    prs = {"r": {
        "1": _pr("2026-10-01T00:00:00Z", draft=True),
        "2": {"c": "not a date"},
        "3": _pr("2026-10-02T00:00:00Z"),
    }}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert out["open_at_end"]["2026-10"] == 1


def test_median_hours_to_merge_counts_merges_in_that_month():
    prs = {"r": {
        "1": _pr("2026-10-01T00:00:00Z", merged="2026-10-01T10:00:00Z"),   # 10 h
        "2": _pr("2026-10-02T00:00:00Z", merged="2026-10-03T00:00:00Z"),   # 24 h
        "3": _pr("2026-09-01T00:00:00Z", merged="2026-10-10T00:00:00Z"),   # 933 h, merged Oct
        "4": _pr("2026-10-02T00:00:00Z", closed="2026-10-04T00:00:00Z"),   # closed, not merged
    }}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert out["merged_n"]["2026-10"] == 3
    assert out["median_hours_to_merge"]["2026-10"] == 24.0


def test_merge_rankings_exclude_drafts_and_out_of_window_prs():
    prs = {"r": {
        "1": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-01T10:00:00Z"},
        "2": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-03T00:00:00Z"},
        "3": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-02T00:00:00Z"},
        "4": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-01T01:00:00Z", "d": 1},
        "5": {"c": "2026-09-01T00:00:00Z", "m": "2026-09-01T01:00:00Z"},
        "6": {"c": "2026-10-01T00:00:00Z"},
    }}
    out = C.pr_health_metrics(prs, ["2026-10"], NOW)
    assert [p["number"] for p in out["fastest_merged"]] == ["1", "3", "2"]
    assert [p["number"] for p in out["slowest_merged"]] == ["2", "3", "1"]


def test_month_with_no_prs_gives_none_not_zero():
    out = C.pr_health_metrics({"r": {}}, ["2026-10"], NOW)
    assert out["open_at_end"]["2026-10"] == 0
    assert out["median_open_age_days"]["2026-10"] is None
    assert out["stale_share"]["2026-10"] is None
    assert out["median_hours_to_merge"]["2026-10"] is None


def test_current_month_is_measured_up_to_now():
    prs = {"r": {"1": _pr("2026-12-14T12:00:00Z")}}      # 1 day old at NOW
    out = C.pr_health_metrics(prs, ["2026-12"], NOW)
    assert out["median_open_age_days"]["2026-12"] == pytest.approx(1.0)


def test_prs_across_repos_are_pooled():
    prs = {"a": {"1": _pr("2026-10-10T00:00:00Z")}, "b": {"1": _pr("2026-10-10T00:00:00Z")}}
    assert C.pr_health_metrics(prs, ["2026-10"], NOW)["open_at_end"]["2026-10"] == 2


# --- compute_community ---------------------------------------------------

def test_compute_community_shape():
    data = {"r": _repo(m2026_09={"alice": 1})}
    out = C.compute_community(data, {"r": {}}, "2026-08", "2026-10", NOW)
    assert out["months"] == ["2026-08", "2026-09", "2026-10"]
    assert out["partial_month"] == "2026-10"
    assert "contributors" in out and "pull_requests" in out


def test_compute_community_without_pr_records_leaves_out_pull_requests():
    out = C.compute_community({}, None, "2026-08", "2026-10", NOW)
    assert "pull_requests" not in out


def test_quarterly_metrics_recompute_unique_contributors_and_pr_medians():
    data = {"r": _repo(
        m2026_10={"alice": 2},
        m2026_11={"alice": 1, "bob": 1},
        m2026_12={"bob": 2},
    )}
    prs = {"r": {
        "1": {"c": "2026-10-01T00:00:00Z", "m": "2026-10-01T10:00:00Z"},
        "2": {"c": "2026-11-01T00:00:00Z", "m": "2026-12-01T00:00:00Z"},
    }}
    out = C.compute_community(data, prs, "2026-10", "2026-12", datetime(2026, 12, 10, tzinfo=UTC))
    q = out["quarterly"]
    assert q["periods"] == ["2026-Q4"]
    assert q["contributors"]["active"]["2026-Q4"] == 2
    assert q["pull_requests"]["median_hours_to_merge"]["2026-Q4"] == 365.0
