"""This round's change to the receive path, measured against what it replaced.

Deciding which counter an update moves is asked once per update on the receive
path, and the round that put containers in counter order made it the most
expensive thing there. It was an isinstance chain, so an update that moves no
counter at all only found that out by falling through every check in it, and
that is most of the updates there are.

Which counter a constructor moves is a property of the constructor. The pts
lists are class membership, and every constructor in the schema carrying a qts
field declares it as a plain int, so no instance of such a type can turn up
without one. So the chain runs once per constructor and the answer is kept.
What stays per update is a channel update that does not say which channel,
which is a value rather than a type.

Two shapes of the same function:

* the chain, the shape before this round, reproduced here from the code it
  replaced so that both can be run against each other in one process.
* the table, which ships: one dict lookup on the type, then the same Counter
  built the same way.

Both are run over five mixes of updates, because the chain's cost depends
entirely on how far down it the answer is, and the mix that matters is the one
with hardly any counted updates in it. The two are checked for identical
answers on every mix before either is timed.

Alternating passes, median reported, for the reason benchmarks/README.md gives.

The last block puts the saving against the receive path as a whole, because a
function several times faster is worth whatever share of that path it had.
"""

from __future__ import annotations

import statistics
import time
from typing import Any, Callable

from sunnygram.raw import types
from sunnygram.tl.core import TLReader
from sunnygram.updates.manager import _in_counter_order
from sunnygram.updates.state import (
    _CHANNEL_PTS,
    _COMMON_PTS,
    Counter,
    _channel_id,
    _qts_of,
    counter_of,
)

PASSES = 15

PEER = types.PeerUser(user_id=7)
CHANNEL = types.PeerChannel(channel_id=55)


def chain_counter_of(update: object) -> Counter | None:
    """The shape before this round: every check asked of every update."""
    if isinstance(update, _CHANNEL_PTS):
        channel_id = _channel_id(update)
        if channel_id == 0:
            return None
        return Counter(
            "channel",
            update.pts,  # type: ignore[attr-defined]
            update.pts_count,  # type: ignore[attr-defined]
            channel_id=channel_id,
        )
    if isinstance(update, _COMMON_PTS):
        return Counter(
            "pts",
            update.pts,  # type: ignore[attr-defined]
            update.pts_count,  # type: ignore[attr-defined]
        )
    qts = _qts_of(update)
    if qts is not None:
        return Counter("qts", qts, 1)
    if isinstance(update, (types.UpdateShortMessage, types.UpdateShortChatMessage)):
        return Counter(
            "pts",
            update.pts,  # type: ignore[attr-defined]
            update.pts_count,  # type: ignore[attr-defined]
        )
    if isinstance(update, types.UpdateShortSentMessage):
        return Counter(
            "pts",
            update.pts,  # type: ignore[attr-defined]
            update.pts_count,  # type: ignore[attr-defined]
        )
    return None


def chain_in_counter_order(
    updates: list[Any],
) -> list[tuple[Any, Counter | None]]:
    """The ordering pass as it stood, asking the chain for every counter.

    A copy of _in_counter_order with one line different, which is the line
    this round changed. Keeping it here is what makes the two comparable: the
    alternative is timing the shipped pass against a bare comprehension, and a
    comprehension does none of the scanning, so it would read as a loss on the
    containers where the scanning is the work.
    """
    pairs: list[tuple[Any, Counter | None]] = []
    latest: dict[tuple[str, int], int] = {}
    behind = False
    for update in updates:
        counter = chain_counter_of(update)
        pairs.append((update, counter))
        if counter is None:
            continue
        stream = (counter.kind, counter.channel_id)
        mark = counter.value - counter.count
        if mark < latest.get(stream, mark):
            behind = True
        latest[stream] = mark
    if not behind:
        return pairs

    marks: dict[int, int] = {}
    slots: dict[tuple[str, int], list[int]] = {}
    for index, (_, counter) in enumerate(pairs):
        if counter is None:
            continue
        marks[index] = counter.value - counter.count
        slots.setdefault((counter.kind, counter.channel_id), []).append(index)
    ordered = list(pairs)
    for where in slots.values():
        for slot, index in zip(where, sorted(where, key=marks.__getitem__)):
            ordered[slot] = pairs[index]
    return ordered


def a_message(pts: int) -> Any:
    """One message, which moves pts by one."""
    return types.UpdateNewMessage(
        message=types.Message(
            id=pts, peer_id=PEER, from_id=PEER, date=1700000000, message="hello"
        ),
        pts=pts,
        pts_count=1,
    )


def a_receipt(pts: int) -> Any:
    """A read receipt, which moves nothing and carries the pts it leaves."""
    return types.UpdateReadHistoryInbox(
        peer=PEER, max_id=pts, still_unread_count=0, pts=pts, pts_count=0
    )


def a_channel_message(pts: int) -> Any:
    """A message in a channel, which counts there and nowhere else."""
    return types.UpdateNewChannelMessage(
        message=types.Message(
            id=pts, peer_id=CHANNEL, from_id=PEER, date=1700000000, message="hello"
        ),
        pts=pts,
        pts_count=1,
    )


def a_channel_pin(pts: int) -> Any:
    """A channel update that names its channel instead of carrying a message."""
    return types.UpdatePinnedChannelMessages(
        channel_id=55, messages=[pts], pts=pts, pts_count=1
    )


def an_uncounted(n: int) -> Any:
    """Someone typing: nothing to replay in order, so no counter at all."""
    return types.UpdateUserTyping(user_id=n, action=types.SendMessageTypingAction())


def a_qts(qts: int) -> Any:
    """A bot event, which counts in qts."""
    return types.UpdateChannelParticipant(
        channel_id=55, date=1700000000, actor_id=7, user_id=8, qts=qts
    )


MIXES: dict[str, list[Any]] = {
    "counted pts, messages and receipts": [
        make(pts) for pts in range(101, 111) for make in (a_message, a_receipt)
    ],
    "uncounted, which is most of them": [an_uncounted(i) for i in range(20)],
    "channel pts, through the message": [
        a_channel_message(pts) for pts in range(101, 121)
    ],
    "channel pts, channel named": [a_channel_pin(pts) for pts in range(101, 121)],
    "qts": [a_qts(qts) for qts in range(1, 21)],
    "a container as they actually arrive": (
        [a_message(101), a_receipt(101), a_channel_message(201)]
        + [an_uncounted(i) for i in range(17)]
    ),
}


def rate(work: Callable[[], Any], rounds: int) -> float:
    work()
    start = time.perf_counter()
    for _ in range(rounds):
        work()
    return rounds / (time.perf_counter() - start)


def drain(decide: Callable[[object], Any], updates: list[Any]) -> int:
    counted = 0
    for update in updates:
        if decide(update) is not None:
            counted += 1
    return counted


def report(name: str, before: list[float], after: list[float], each: int) -> None:
    was, now = statistics.median(before), statistics.median(after)
    print(
        f"  {name:<38} {1 / was / each * 1e6:>5.2f} us -> "
        f"{1 / now / each * 1e6:>5.2f} us/update   {(now - was) / was * 100:+.0f}%"
    )


def same_answers() -> None:
    """The point of the round, before any of it is timed."""
    for label, updates in MIXES.items():
        chain = [chain_counter_of(update) for update in updates]
        table = [counter_of(update) for update in updates]
        assert chain == table, label


def one_container() -> bytes:
    """Twenty messages on the wire, for the share of the whole receive path."""
    container = types.Updates(
        updates=[a_message(pts) for pts in range(101, 121)],
        users=[],
        chats=[],
        date=1700000000,
        seq=0,
    )
    return bytes(container.to_bytes())


def read_one(payload: bytes) -> Any:
    return TLReader(payload).read_object()


if __name__ == "__main__":
    same_answers()
    print(f"median of {PASSES} alternating passes, chain -> table")

    print("\n== deciding which counter an update moves ==")
    for label, updates in MIXES.items():
        rounds = max(40000 // len(updates), 20)
        chained: list[float] = []
        tabled: list[float] = []
        for _ in range(PASSES):
            chained.append(rate(lambda: drain(chain_counter_of, updates), rounds))
            tabled.append(rate(lambda: drain(counter_of, updates), rounds))
        report(label, chained, tabled, len(updates))

    print("\n== the whole ordering pass, which is what the manager calls ==")
    for label, updates in MIXES.items():
        rounds = max(40000 // len(updates), 20)
        before: list[float] = []
        after: list[float] = []
        for _ in range(PASSES):
            before.append(rate(lambda: chain_in_counter_order(updates), rounds))
            after.append(rate(lambda: _in_counter_order(updates), rounds))
        report(label, before, after, len(updates))

    print("\n== against the receive path it sits on ==")
    # Containers are read once up front rather than inside the timed loop. The
    # read is forty times the ordering, so timing both together measures the
    # read and calls the difference a result. These are still freshly
    # deserialized objects, forty distinct containers of them, which is the
    # part reusing one list would get wrong.
    payload = one_container()
    batch = [read_one(payload).updates for _ in range(40)]
    reads: list[float] = []
    chained_path: list[float] = []
    tabled_path: list[float] = []
    for _ in range(PASSES):
        reads.append(rate(lambda: read_one(payload), 500))
        chained_path.append(
            rate(lambda: [chain_in_counter_order(u) for u in batch], 50)
        )
        tabled_path.append(rate(lambda: [_in_counter_order(u) for u in batch], 50))
    read = 1 / statistics.median(reads) * 1e6
    was = 1 / statistics.median(chained_path) * 1e6 / len(batch)
    now = 1 / statistics.median(tabled_path) * 1e6 / len(batch)
    print(f"  reading a 20-message container        {read:>8.1f} us")
    print(f"  putting one in counter order, before  {was:>8.1f} us")
    print(f"  putting one in counter order, now     {now:>8.1f} us   "
          f"{(was - now) / was * 100:+.0f}%")
    print(
        f"  the ordering's share of the two       "
        f"{was / (read + was) * 100:>7.1f}% -> {now / (read + now) * 100:.1f}%"
    )
