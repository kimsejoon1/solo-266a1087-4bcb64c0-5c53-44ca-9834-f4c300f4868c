import pytest

from preempt.model import Priority, ValidationError
from tests.conftest import pod_by_name, drill_by_id


def test_plan_rejects_pod_on_other_partition(engine):
    a = engine.pods["pod-001"]
    with pytest.raises(ValidationError, match="不能用于分区 1"):
        engine.plan(1, 1, 0, 10, [a.uid])


def test_plan_rejects_emergency_priority_pod(engine):
    high = next(p for p in engine.pods.values() if p.priority == Priority.EMERGENCY)
    with pytest.raises(ValidationError, match="不是低优先级"):
        engine.plan(0, 1, 0, 10, [high.uid])


def test_plan_rejects_sum_over_budget(engine):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    # 4 + 3 == 7 seconds planned; a 6 second budget is too small.
    with pytest.raises(ValidationError, match="超过上限"):
        engine.plan(0, 4, 1, 6, [a.uid, b.uid])


def test_plan_rejects_insufficient_cores_after_stop(engine):
    # Partition 0 has 10 free cores; stopping b (6 cores) leaves headroom of
    # 16, so a 17-core emergency pod must be rejected.
    b = engine.pods["pod-002"]
    with pytest.raises(ValidationError, match="核，不足"):
        engine.plan(0, 17, 1, 10, [b.uid])


def test_plan_rejects_insufficient_hugepages_after_stop(engine):
    # Free pages 10 + released 3 = 13; requiring 14 must fail.
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    with pytest.raises(ValidationError, match="大页，不足"):
        engine.plan(0, 12, 14, 10, [a.uid, b.uid])


def test_plan_rejects_duplicate_and_empty_selection(engine):
    a = engine.pods["pod-001"]
    with pytest.raises(ValidationError, match="重复"):
        engine.plan(0, 1, 0, 10, [a.uid, a.uid])
    with pytest.raises(ValidationError, match="至少勾选"):
        engine.plan(0, 1, 0, 10, [])


def test_plan_rejects_non_running_pod(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    clock.advance(5)
    with pytest.raises(ValidationError, match="不能再次停机"):
        engine.plan(0, 1, 0, 10, [a.uid])


def test_plan_accepts_valid_selection(engine):
    result = engine.plan(0, 12, 4, 10, ["pod-001", "pod-002"])
    assert result["ok"] is True
    assert result["total_seconds"] == 7.0
    assert result["remaining_cores_after"] == 24
    assert result["remaining_hugepages_after"] == 13


def test_plan_is_side_effect_free(engine):
    before = engine.snapshot()
    engine.plan(0, 12, 4, 10, ["pod-001", "pod-002"])
    after = engine.snapshot()
    assert before["pods"] == after["pods"]
    assert before["partitions"] == after["partitions"]
    assert after["has_active_drill"] is False


def test_second_drill_is_blocked_while_one_is_active(engine):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    with pytest.raises(ValidationError, match="尚未结束"):
        engine.start_drill(0, 1, 0, 10, ["pod-003"])


def test_add_pod_rejects_overcommit(engine):
    with pytest.raises(ValidationError, match="核数不足"):
        engine.add_pod(name="too-big", numa_partition=0, priority=Priority.LOW,
                       cores=11, hugepages=0)


# ---------------------------------------------------------------------- happy
def test_all_success_launches_emergency_pod(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    drill = engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    assert drill.emergency_state.value == "pending"

    clock.advance(3)                     # b (3 s) has reported, a (4 s) pending
    state = engine.snapshot()
    assert pod_by_name(state, "video-transcode-b")["state"] == "succeeded"
    assert pod_by_name(state, "video-transcode-a")["state"] == "draining"
    record = drill_by_id(state, drill.drill_id)
    assert record["status"] == "running"
    assert record["in_flight_count"] == 1
    assert record["delivered_count"] == 1
    assert state["partitions"][0]["free_cores"] == 16      # 10 + 6

    clock.advance(2)                     # t = 5, a's receipt (t=4) arrived
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert record["status"] == "succeeded"
    assert record["emergency_state"] == "running"
    assert record["elapsed"] == 4.0
    assert record["emergency_pod_uid"]
    emergency = pod_by_name(state, "emergency-drill-001")
    assert emergency["state"] == "running"
    assert emergency["cores"] == 12 and emergency["hugepages"] == 4
    # free = 10 + 14 - 12 cores, 10 + 3 - 4 pages
    assert state["partitions"][0]["free_cores"] == 12
    assert state["partitions"][0]["free_hugepages"] == 9


def test_elapsed_freezes_at_last_receipt(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    drill = engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    clock.advance(1)
    assert engine.drills[drill.drill_id].elapsed(clock()) == 1
    clock.advance(10)
    state = engine.snapshot()
    record = drill_by_id(state, drill.drill_id)
    assert record["elapsed"] == 4.0
    assert record["status"] == "succeeded"


def test_stop_progress_reports_per_pod_result(engine, clock):
    a, b = engine.pods["pod-001"], engine.pods["pod-002"]
    drill = engine.start_drill(0, 12, 4, 10, [a.uid, b.uid])
    clock.advance(3)
    record = drill_by_id(engine.snapshot(), drill.drill_id)
    by_uid = {r["pod_uid"]: r for r in record["requests"]}
    assert by_uid[a.uid]["result"] == "in_flight"
    assert by_uid[b.uid]["result"] == "success"
    assert by_uid[b.uid]["delivered_at"] == 3.0
