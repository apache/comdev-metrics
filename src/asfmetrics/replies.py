"""How quickly mailing list threads get a first reply.

Pure functions over the two lists a Pony Mail ``stats.json`` reply carries:

``thread_struct``
    A tree. Each node has ``tid`` (the message id), ``epoch`` (when it was
    sent) and ``children`` (the replies to it).
``emails``
    One entry per message, with ``id`` (matches ``tid``), ``from`` and ``epoch``.

Definitions (they follow the Iceberg and Cassandra project health sites):

* A *thread* is a tree in ``thread_struct``. It belongs to the month its first
  message was sent, in UTC.
* A *reply* is a message in that thread from someone other than the person who
  started it, sent before the end of that month.
* A thread is *unanswered* if it has no reply by the end of its month.
* *Time to first reply* is the time from the first message to the earliest
  reply, for threads that have one.

The server caps ``emails[]`` on busy months, so some messages have no sender.
A thread whose first message has a "Re:" subject is a reply to something
outside the fetched window, and is left out. A thread whose first message is
missing cannot be judged. A thread with no
reply that also has messages we cannot see might have one, so it is not called
unanswered either. Both are counted in ``skipped`` instead.
"""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from statistics import median

# A fetch that covers only some months cuts off the start of threads begun
# earlier: the first message we can see is then a reply, and it looks like a
# thread of its own. Such a reply keeps its "Re:" subject, so it is skipped.
_REPLY_SUBJECT = re.compile(r"^\s*re(\[\d+\])?\s*:", re.IGNORECASE)


def _month_of(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m")


def _month_end_epoch(month: str) -> int:
    y, m = int(month[:4]), int(month[5:7])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return int(datetime(y, m, 1, tzinfo=UTC).timestamp())


def _walk(root: dict):
    """Yield every node of a thread, without recursion (threads can be deep)."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.get("children") or [])


def reply_metrics(
    thread_struct: list | None,
    emails: list | None,
    sender_key: Callable[[str], str | None],
) -> dict[str, dict]:
    """Work out reply numbers per month.

    ``sender_key`` turns a raw ``from`` value into a stable identity, so one
    person writing twice is recognised as one person.

    Returns {month: {threads, answered, unanswered, skipped,
    median_hours_to_reply}}. ``threads`` is answered plus unanswered, the
    threads we could judge. ``median_hours_to_reply`` is None when no thread
    that month was answered.
    """
    senders: dict[str, str | None] = {}
    for e in emails or []:
        mid = e.get("id") or e.get("mid")
        if mid:
            senders[mid] = sender_key(e.get("from", ""))

    per_month: dict[str, dict] = {}
    hours: dict[str, list[float]] = {}

    for root in thread_struct or []:
        start = root.get("epoch")
        if start is None:
            continue
        if _REPLY_SUBJECT.match(root.get("subject") or ""):
            continue
        month = _month_of(start)
        bucket = per_month.setdefault(
            month, {"threads": 0, "answered": 0, "unanswered": 0, "skipped": 0}
        )

        author = senders.get(root.get("tid"))
        if author is None:
            bucket["skipped"] += 1
            continue

        end = _month_end_epoch(month)
        first_reply = None
        unseen = False
        for node in _walk(root):
            if node is root:
                continue
            who = senders.get(node.get("tid"))
            if who is None:
                unseen = True
                continue
            when = node.get("epoch")
            if who != author and when is not None and start <= when < end:
                if first_reply is None or when < first_reply:
                    first_reply = when

        if first_reply is not None:
            bucket["answered"] += 1
            bucket["threads"] += 1
            hours.setdefault(month, []).append((first_reply - start) / 3600)
        elif unseen:
            bucket["skipped"] += 1
        else:
            bucket["unanswered"] += 1
            bucket["threads"] += 1

    for month, bucket in per_month.items():
        values = hours.get(month)
        bucket["median_hours_to_reply"] = round(median(values), 1) if values else None
    return per_month
