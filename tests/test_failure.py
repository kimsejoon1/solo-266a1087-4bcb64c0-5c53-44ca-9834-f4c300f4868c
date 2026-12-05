import pytest

from preempt.engine import DrillEngine
from preempt.model import Priority
from tests.conftest import drill_by_id, pod_by_name


@pytest.fixture
def small(clock):
    """Partition with three low-priority pods, all stopped together."""
    eng = DrillEngine(clock)
    eng.add_partition(0, cores=16, hugepages=8)
    eng.add_pod(name="p1", numa_partition=0, priority=Priority.LOW,
                cores=4, hugepages=1, stop_seconds=2, will_succeed=True)
    eng.add_pod(name="p2", numa_partition=0, priority=Priority.LOW,
                cores=4, hugepages=2, stop_seconds=4, will_succeed=False)
    eng.add_pod(name="p3", numa_partition=0, priority=Priority.LOW,
                cores=2, hugepages=1, stop_seconds=6, will_succeed=True)
    eng.add_partition(1, cores=8, hugepages=4)
    return eng


def test_failure_cancels_launch_but_later_receipts_still_apply(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    # make the short pod fail and the long pod succeed
    engine.configure_pod(a.uid, stop_seconds=4, will_succeed=True)
    engine.configure_pod(b.uid, stop_seconds=3, will_succeed=False)
    drill = engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])

    clock.advance(3)                        # b fails at t=3
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert record["emergency_state"] == "cancelled"
    assert record["status"] == "cancelled"
    assert record["failed_count"] == 1
    assert pod_by_name(state, "video-transcode-b")["state"] == "failed"
    assert pod_by_name(state, "video-transcode-a")["state"] == "draining"
    # b's resources are NOT released, a's not yet either
    assert state["partitions"][0]["free_cores"] == 10
    assert record["emergency_pod_uid"] is None

    clock.advance(1)                        # a succeeds at t=4
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert pod_by_name(state, "video-transcode-a")["state"] == "succeeded"
    assert state["partitions"][0]["free_cores"] == 18     # only a released
    assert state["partitions"][0]["free_hugepages"] == 12
    assert record["finished_at"] == 4.0
    assert record["emergency_state"] == "cancelled"
    assert record["elapsed"] == 4.0
    assert not any(p["name"] == "emergency-drill-001" for p in state["pods"])


def test_failure_when_other_receipts_still_in_flight_keeps_them(engine, clock):
    """The failed receipt arrives first; the in-flight one still converges."""
    a, c = engine.pods["pod-001"], engine.pods["pod-003"]
    engine.configure_pod(a.uid, stop_seconds=8, will_succeed=True)
    engine.configure_pod(c.uid, stop_seconds=2, will_succeed=False)
    drill = engine.start_drill(0, 12, 4, 10, [a.uid, c.uid])

    clock.advance(2)                        # c fails first
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert record["status"] == "cancelled"
    assert record["in_flight_count"] == 1   # a still converging

    clock.advance(6)                        # a's receipt at t=8
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert pod_by_name(state, "video-transcode-a")["state"] == "succeeded"
    assert state["partitions"][0]["free_cores"] == 18
    assert record["status"] == "cancelled"
    assert record["finished_at"] == 8.0


def test_failed_pod_resources_are_never_released(engine, clock):
    a = engine.pods["pod-001"]
    engine.configure_pod(a.uid, will_succeed=False)
    engine.start_drill(0, 8, 2, 10, [a.uid])
    clock.advance(10)
    state = engine.snapshot()
    assert pod_by_name(state, "video-transcode-a")["state"] == "failed"
    assert state["partitions"][0]["free_cores"] == 10       # unchanged
    assert state["partitions"][0]["hugepages_in_use"] == 6


def test_second_drill_allowed_after_failed_one_finishes(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    engine.configure_pod(b.uid, will_succeed=False)
    first = engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    clock.advance(5)
    engine.snapshot()
    assert engine.drills[first.drill_id].finished_at is not None
    second = engine.start_drill(0, 8, 2, 10, ["pod-003"])
    assert second.drill_id == "drill-002"


def test_vanished_pod_receipt_is_cancelled_without_crashing(engine, clock):
    """A pod removed behind the engine's back yields a failed receipt, not a crash."""
    a = engine.pods["pod-001"]
    drill = engine.start_drill(0, 8, 2, 10, [a.uid])
    del engine.pods[a.uid]
    clock.advance(5)
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert record["status"] == "cancelled"
    assert record["emergency_pod_uid"] is None
    assert record["finished_at"] == drill.started_at
