"""Tests for asfmetrics/replies.py: first-reply numbers from Pony Mail threads."""

from datetime import UTC, datetime

import pytest

from asfmetrics import replies as R
from asfmetrics.collectors import mailing_lists as ML

H = 3600


def ts(year, month, day, hour=0):
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp())


def email(mid, who, epoch):
    return {"id": mid, "from": f'"{who}" <{who.lower().replace(" ", "")}@example.org>', "epoch": epoch}


def node(tid, epoch, *children, subject="A topic"):
    return {"tid": tid, "epoch": epoch, "subject": subject, "children": list(children)}


def metrics(threads, emails):
    return R.reply_metrics(threads, emails, ML._normalize_sender)


# --- answered and unanswered ------------------------------------------------

def test_answered_thread_has_hours_to_first_reply():
    start = ts(2026, 10, 5, 8)
    threads = [node("a", start, node("b", start + 3 * H))]
    emails = [email("a", "Ann", start), email("b", "Bo", start + 3 * H)]
    out = metrics(threads, emails)["2026-10"]
    assert out == {"threads": 1, "answered": 1, "unanswered": 0, "skipped": 0,
                   "median_hours_to_reply": 3.0}


def test_thread_with_no_replies_is_unanswered():
    start = ts(2026, 10, 5)
    out = metrics([node("a", start)], [email("a", "Ann", start)])["2026-10"]
    assert out["unanswered"] == 1 and out["answered"] == 0
    assert out["median_hours_to_reply"] is None


def test_reply_from_the_author_does_not_count():
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("b", start + H))]
    emails = [email("a", "Ann", start), email("b", "Ann", start + H)]
    assert metrics(threads, emails)["2026-10"]["unanswered"] == 1


def test_first_reply_is_the_earliest_one_not_the_first_listed():
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("late", start + 10 * H), node("early", start + 2 * H))]
    emails = [email("a", "Ann", start), email("late", "Bo", start + 10 * H),
              email("early", "Cy", start + 2 * H)]
    assert metrics(threads, emails)["2026-10"]["median_hours_to_reply"] == 2.0


def test_reply_found_deep_in_the_tree():
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("b", start + H, node("c", start + 2 * H)))]
    emails = [email("a", "Ann", start), email("b", "Ann", start + H),
              email("c", "Bo", start + 2 * H)]
    out = metrics(threads, emails)["2026-10"]
    assert out["answered"] == 1 and out["median_hours_to_reply"] == 2.0


def test_median_of_several_threads():
    s = ts(2026, 10, 5)
    threads = [node("a1", s, node("b1", s + 1 * H)),
               node("a2", s, node("b2", s + 5 * H)),
               node("a3", s, node("b3", s + 9 * H))]
    emails = [email("a1", "Ann", s), email("b1", "Bo", s + H),
              email("a2", "Ann", s), email("b2", "Bo", s + 5 * H),
              email("a3", "Ann", s), email("b3", "Bo", s + 9 * H)]
    assert metrics(threads, emails)["2026-10"]["median_hours_to_reply"] == 5.0


# --- the month boundary -------------------------------------------------------

def test_reply_after_the_month_ends_does_not_count():
    start = ts(2026, 10, 31, 22)
    threads = [node("a", start, node("b", ts(2026, 11, 2)))]
    emails = [email("a", "Ann", start), email("b", "Bo", ts(2026, 11, 2))]
    out = metrics(threads, emails)
    assert out["2026-10"]["unanswered"] == 1


def test_thread_belongs_to_the_month_it_started():
    threads = [node("a", ts(2026, 10, 31, 22), node("b", ts(2026, 10, 31, 23))),
               node("c", ts(2026, 11, 1, 1))]
    emails = [email("a", "Ann", ts(2026, 10, 31, 22)), email("b", "Bo", ts(2026, 10, 31, 23)),
              email("c", "Ann", ts(2026, 11, 1, 1))]
    out = metrics(threads, emails)
    assert out["2026-10"]["answered"] == 1
    assert out["2026-11"]["unanswered"] == 1


def test_december_rolls_into_january():
    start = ts(2026, 12, 31, 10)
    threads = [node("a", start, node("b", ts(2027, 1, 1)))]
    emails = [email("a", "Ann", start), email("b", "Bo", ts(2027, 1, 1))]
    assert metrics(threads, emails)["2026-12"]["unanswered"] == 1


# --- people -------------------------------------------------------------------

def test_list_rewritten_senders_are_told_apart():
    """Both senders share the list's address; they are still two people."""
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("b", start + H))]
    emails = [
        {"id": "a", "from": '"Ann Lee via dev" <de...@x.apache.org>', "epoch": start},
        {"id": "b", "from": '"Bo Chan via dev" <de...@x.apache.org>', "epoch": start + H},
    ]
    assert metrics(threads, emails)["2026-10"]["answered"] == 1


# --- incomplete data ------------------------------------------------------------

def test_root_without_a_sender_is_skipped():
    start = ts(2026, 10, 5)
    out = metrics([node("a", start)], [])["2026-10"]
    assert out["skipped"] == 1 and out["threads"] == 0


def test_unanswered_with_unseen_messages_is_skipped_not_unanswered():
    """A message we cannot see might be the reply."""
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("hidden", start + H))]
    out = metrics(threads, [email("a", "Ann", start)])["2026-10"]
    assert out["skipped"] == 1 and out["unanswered"] == 0


def test_answered_thread_with_unseen_messages_still_counts():
    start = ts(2026, 10, 5)
    threads = [node("a", start, node("b", start + H), node("hidden", start + 2 * H))]
    emails = [email("a", "Ann", start), email("b", "Bo", start + H)]
    assert metrics(threads, emails)["2026-10"]["answered"] == 1


def test_root_with_a_re_subject_is_left_out():
    """A reply whose parent is outside the fetched window looks like a thread start."""
    start = ts(2026, 10, 5)
    threads = [node("a", start, subject="Re: something older")]
    assert metrics(threads, [email("a", "Ann", start)]) == {}


@pytest.mark.parametrize("subject", ["Re: x", "RE: x", "re:x", "  Re[2]: x"])
def test_re_subject_forms(subject):
    assert R._REPLY_SUBJECT.match(subject)


@pytest.mark.parametrize("subject", ["Regarding x", "Release 1.0", "[VOTE] x", ""])
def test_non_re_subjects_are_kept(subject):
    assert not R._REPLY_SUBJECT.match(subject)


def test_empty_and_missing_input():
    assert metrics(None, None) == {}
    assert metrics([], []) == {}
    assert metrics([{"tid": "a", "children": []}], [email("a", "Ann", 0)]) == {}


def test_deep_thread_does_not_overflow_the_stack():
    start = ts(2026, 10, 5)
    leaf = node("n0", start + 5)
    emails = [email("n0", "Ann", start + 5)]
    top = leaf
    for i in range(1, 3000):
        top = node(f"n{i}", start + 5 + i, top)
        emails.append(email(f"n{i}", "Ann", start + 5 + i))
    root = node("root", start, top)
    emails.append(email("root", "Ann", start))
    assert metrics([root], emails)["2026-10"]["unanswered"] == 1
