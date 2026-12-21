"""Which Kafka offsets are safe to commit while jobs finish out of order."""

from callbacks.workers.compute_kafka import OffsetTracker

P0 = ("jobs", 0)
P1 = ("jobs", 1)


def test_commit_position_stops_at_the_oldest_unfinished_message() -> None:
    tracker = OffsetTracker()
    for offset in (5, 6, 7, 8):
        tracker.received(P0, offset)
    tracker.received(P1, 40)

    tracker.finished(P0, 6)
    tracker.finished(P0, 8)
    tracker.finished(P1, 40)
    # Offset 5 is still running, so partition 0 can't move past it.
    assert tracker.to_commit() == {P0: 5, P1: 41}

    tracker.finished(P0, 5)
    # The gap closed: the position jumps over 6 to the next unfinished one.
    assert tracker.to_commit() == {P0: 7, P1: 41}

    tracker.finished(P0, 7)
    assert tracker.to_commit() == {P0: 9, P1: 41}


def test_only_positions_that_moved_are_committed_again() -> None:
    tracker = OffsetTracker()
    tracker.received(P0, 5)
    tracker.finished(P0, 5)
    tracker.committed(tracker.to_commit())
    assert tracker.to_commit() == {}

    tracker.received(P0, 6)
    tracker.finished(P0, 6)
    assert tracker.to_commit() == {P0: 7}


def test_a_revoked_partition_is_forgotten() -> None:
    tracker = OffsetTracker()
    tracker.received(P0, 5)
    tracker.drop([P0])

    tracker.finished(P0, 5)  # The job of a partition that was taken away ends.
    assert tracker.to_commit() == {}
