"""Tests for cross-partition huge-page transfers.

Covers the settlement rules from the operations brief:

* only one transfer at a time, receipts settle by simulated due time;
* source capacity is deducted only after the remove receipt, target capacity
  grows only after the add receipt;
* the source may only give away pages that are free while still reserving the
  pages an accepted drill needs;
* any failed step restores both partitions' original capacities, while drill
  stop/launch results are kept;
* target-side drills keep working during the wait; source-side drills that
  would need the reserved pages are told to wait;
* reset restores seed capacities and clears unfinished transfers.
"""

import time

import pytest

from preempt.model import ValidationError
from tests.conftest import drill_by_id, pod_by_name


def part(state, index):
    return next(p for p in state["partitions"] if p["index"] == index)


def transfer_by_id(state, transfer_id):
    return next(t for t in state["transfers"] if t["transfer_id"] == transfer_id)


# --------------------------------------------------------------------- happy
def test_transfer_happy_path_settles_by_receipt(engine, clock):
    # Seed: partition 0 = 16 pages (10 free), partition 1 = 12 pages (7 free).
    transfer = engine.start_transfer(0, 1, 2, remove_seconds=3,
                                     remove_will_succeed=True,
                                     add_seconds=2, add_will_succeed=True)
    assert transfer.state.value == "removing"

    clock.advance(2)
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "removing"
    assert record["remove_step"]["result"] == "in_flight"
    assert record["add_step"]["result"] == "queued"
    # Nothing has changed on either partition yet.
    assert part(state, 0)["total_hugepages"] == 16
    assert part(state, 1)["total_hugepages"] == 12
    assert part(state, 0)["outgoing_hugepages"] == 2
    assert part(state, 1)["incoming_hugepages"] == 2

    clock.advance(1)                       # remove receipt at t=3
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "adding"
    assert record["remove_step"]["result"] == "success"
    assert record["add_step"]["result"] == "in_flight"
    # Source confirmed: its capacity is already deducted, target untouched.
    assert part(state, 0)["total_hugepages"] == 14
    assert part(state, 0)["free_hugepages"] == 8
    assert part(state, 1)["total_hugepages"] == 12

    clock.advance(2)                       # add receipt at t=5
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "succeeded"
    assert record["finished_at"] == 5.0
    assert record["add_step"]["result"] == "success"
    assert part(state, 0)["total_hugepages"] == 14
    assert part(state, 1)["total_hugepages"] == 14
    assert part(state, 1)["free_hugepages"] == 9
    assert part(state, 0)["outgoing_hugepages"] == 0
    assert part(state, 1)["incoming_hugepages"] == 0
    assert state["active_transfer"] is None


def test_zero_second_steps_settle_immediately(engine):
    transfer = engine.start_transfer(0, 1, 1, 0, True, 0, True)
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "succeeded"
    assert part(state, 0)["total_hugepages"] == 15
    assert part(state, 1)["total_hugepages"] == 13


# ------------------------------------------------------------- interleaving
def test_drill_and_transfer_receipts_interleave_on_one_timeline(engine, clock):
    # Pod a stops at t=4 (success); transfer remove at t=2, add at t=6.
    a = engine.pods["pod-001"]                 # 8 cores / 2 pages, 4 s stop
    transfer = engine.start_transfer(0, 1, 1, remove_seconds=2,
                                     remove_will_succeed=True,
                                     add_seconds=4, add_will_succeed=True)
    drill = engine.start_drill(0, 12, 4, 10, [a.uid])

    clock.advance(2)                           # remove receipt first
    state = engine.snapshot()
    assert transfer_by_id(state, transfer.transfer_id)["state"] == "adding"
    assert part(state, 0)["total_hugepages"] == 15
    assert pod_by_name(state, "video-transcode-a")["state"] == "draining"

    clock.advance(2)                           # pod stop receipt at t=4
    state = engine.snapshot()
    assert pod_by_name(state, "video-transcode-a")["state"] == "succeeded"
    assert drill_by_id(state, drill.drill_id)["status"] == "succeeded"
    # Drill results converged while the transfer add is still in flight.
    assert transfer_by_id(state, transfer.transfer_id)["state"] == "adding"

    clock.advance(2)                           # add receipt at t=6
    state = engine.snapshot()
    assert transfer_by_id(state, transfer.transfer_id)["state"] == "succeeded"
    assert part(state, 1)["total_hugepages"] == 13


# ------------------------------------------------------------ failure paths
def test_failed_add_returns_pages_to_source(engine, clock):
    before0 = part(engine.snapshot(), 0)
    before1 = part(engine.snapshot(), 1)
    transfer = engine.start_transfer(0, 1, 3, remove_seconds=1,
                                     remove_will_succeed=True,
                                     add_seconds=1, add_will_succeed=False)
    clock.advance(1)
    state = engine.snapshot()
    assert part(state, 0)["total_hugepages"] == 13      # source deducted

    clock.advance(1)                                    # add fails at t=2
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "failed"
    assert record["finished_at"] == 2.0
    assert record["add_step"]["result"] == "failed"
    assert "返还" in record["note"]
    # Original capacities restored on both partitions.
    assert part(state, 0)["total_hugepages"] == before0["total_hugepages"]
    assert part(state, 1)["total_hugepages"] == before1["total_hugepages"]
    assert part(state, 0)["free_hugepages"] == before0["free_hugepages"]
    assert part(state, 1)["free_hugepages"] == before1["free_hugepages"]


def test_failed_remove_never_touches_capacity_and_skips_add(engine, clock):
    before0 = part(engine.snapshot(), 0)["total_hugepages"]
    before1 = part(engine.snapshot(), 1)["total_hugepages"]
    transfer = engine.start_transfer(0, 1, 2, remove_seconds=2,
                                     remove_will_succeed=False,
                                     add_seconds=1, add_will_succeed=True)
    clock.advance(2)
    state = engine.snapshot()
    record = transfer_by_id(state, transfer.transfer_id)
    assert record["state"] == "failed"
    assert record["remove_step"]["result"] == "failed"
    assert record["add_step"]["result"] == "skipped"
    assert record["add_step"]["skipped"] is True
    assert part(state, 0)["total_hugepages"] == before0
    assert part(state, 1)["total_hugepages"] == before1
    assert state["active_transfer"] is None


def test_drill_results_are_kept_when_transfer_fails(engine, clock):
    # A drill on the target partition finishes while the transfer fails; its
    # stop and launch results must survive the capacity rollback.
    target_pod = engine.pods["pod-005"]      # batch-render-e on partition 1
    transfer = engine.start_transfer(0, 1, 2, remove_seconds=1,
                                     remove_will_succeed=True,
                                     add_seconds=3, add_will_succeed=False)
    drill = engine.start_drill(1, 6, 2, 10, [target_pod.uid])

    clock.advance(6)                            # drill t=5, add fails t=4
    state = engine.snapshot()
    assert transfer_by_id(state, transfer.transfer_id)["state"] == "failed"
    record = drill_by_id(state, drill.drill_id)
    assert record["status"] == "succeeded"
    assert record["emergency_state"] == "running"
    # Target capacity was restored to its seed value, drill pod still holds.
    assert part(state, 1)["total_hugepages"] == 12
    assert pod_by_name(state, f"emergency-{drill.drill_id}")["state"] == "running"


# ------------------------------------------------------------- admission
def test_transfer_cannot_exceed_free_pages(engine):
    # Partition 0 has 10 free pages.
    with pytest.raises(ValidationError, match="无法调出"):
        engine.start_transfer(0, 1, 11, 1, True, 1, True)


def test_transfer_reserves_pages_for_accepted_source_drill(engine, clock):
    pod = engine.pods["pod-001"]
    engine.configure_pod(pod.uid, stop_seconds=8)
    engine.start_drill(0, 12, 4, 10, [pod.uid])      # needs 4 pages reserved
    # free 10 - reserved 4 -> only 6 transferable
    with pytest.raises(ValidationError, match="预留 4 大页"):
        engine.start_transfer(0, 1, 7, 1, True, 1, True)
    transfer = engine.start_transfer(0, 1, 6, 1, True, 1, True)
    assert transfer.hugepages == 6


def test_transfer_allowed_when_drill_runs_on_target(engine):
    # A drill on the target side must not block the transfer.
    target_pod = engine.pods["pod-005"]
    engine.start_drill(1, 6, 2, 10, [target_pod.uid])
    transfer = engine.start_transfer(0, 1, 2, 2, True, 2, True)
    assert transfer.target_partition == 1


def test_transfer_rejects_same_partition_and_bad_inputs(engine):
    with pytest.raises(ValidationError, match="不能相同"):
        engine.start_transfer(0, 0, 1, 1, True, 1, True)
    with pytest.raises(ValidationError, match="大页数"):
        engine.start_transfer(0, 1, 0, 1, True, 1, True)
    with pytest.raises(ValidationError, match="不存在"):
        engine.start_transfer(0, 9, 1, 1, True, 1, True)


def test_only_one_transfer_at_a_time(engine):
    engine.start_transfer(0, 1, 1, 5, True, 5, True)
    with pytest.raises(ValidationError, match="尚未结束"):
        engine.start_transfer(1, 0, 1, 1, True, 1, True)


def test_transfer_requires_boolean_outcome_flags(engine):
    with pytest.raises(ValidationError, match="布尔值"):
        engine.start_transfer(0, 1, 1, 1, "yes", 1, True)
    with pytest.raises(ValidationError, match="布尔值"):
        engine.start_transfer(0, 1, 1, 1, True, 1, 0)


def test_second_transfer_allowed_after_first_finishes(engine, clock):
    first = engine.start_transfer(0, 1, 1, 1, True, 1, True)
    clock.advance(3)
    engine.snapshot()                          # settle due receipts
    assert engine.transfers[first.transfer_id].finished_at is not None
    second = engine.start_transfer(1, 0, 1, 1, True, 1, True)
    assert second.transfer_id == "transfer-002"


# --------------------------------------------- source waits, target proceeds
def test_source_drill_waits_for_outgoing_transfer(engine, clock):
    engine.start_transfer(0, 1, 2, remove_seconds=5,
                          remove_will_succeed=True,
                          add_seconds=5, add_will_succeed=True)
    pod = engine.pods["pod-003"]                 # releases 2 pages -> 10 free
    # During the wait: 12 pages after stop - 2 outgoing = 10 schedulable,
    # so an 11-page emergency pod must wait for the transfer.
    with pytest.raises(ValidationError, match="等候"):
        engine.plan(0, 1, 11, 10, [pod.uid])
    # A drill that fits the remaining headroom is still admitted.
    ok = engine.plan(0, 1, 9, 10, [pod.uid])
    assert ok["ok"] is True
    assert ok["outgoing_hugepages"] == 2
    assert ok["remaining_hugepages_after"] == 12
    assert ok["schedulable_hugepages_after"] == 10

    clock.advance(10)                            # transfer fully settled
    # Source lost 2 pages (8 free); after the stop the drill needs 10, and
    # the reserve no longer blocks admission.
    plan = engine.plan(0, 1, 10, 10, [pod.uid])
    assert plan["ok"] is True
    assert plan["outgoing_hugepages"] == 0


def test_target_drill_proceeds_during_transfer(engine, clock):
    engine.start_transfer(0, 1, 2, remove_seconds=4,
                          remove_will_succeed=True,
                          add_seconds=4, add_will_succeed=True)
    target_pod = engine.pods["pod-005"]
    drill = engine.start_drill(1, 6, 2, 10, [target_pod.uid])
    clock.advance(5)
    state = engine.snapshot()
    assert drill_by_id(state, drill.drill_id)["status"] == "succeeded"
    # Incoming pages are not counted before the add receipt confirms.
    assert transfer_by_id(state, "transfer-001")["state"] == "adding"
    assert part(state, 1)["incoming_hugepages"] == 2


# -------------------------------------------------------------------- reset
def test_reset_clears_unfinished_transfer_and_restores_capacity(engine, clock):
    engine.start_transfer(0, 1, 3, remove_seconds=10,
                          remove_will_succeed=True,
                          add_seconds=10, add_will_succeed=True)
    clock.advance(1)
    state = engine.snapshot()
    assert len(state["transfers"]) == 1
    engine.reset()
    state = engine.snapshot()
    assert state["transfers"] == []
    assert state["active_transfer"] is None
    assert part(state, 0)["total_hugepages"] == 16
    assert part(state, 1)["total_hugepages"] == 12


def test_reset_after_successful_transfer_restores_seed_capacity(engine, clock):
    engine.start_transfer(0, 1, 4, 1, True, 1, True)
    clock.advance(2)
    state = engine.snapshot()
    assert part(state, 0)["total_hugepages"] == 12
    assert part(state, 1)["total_hugepages"] == 16
    engine.reset()
    state = engine.snapshot()
    assert part(state, 0)["total_hugepages"] == 16
    assert part(state, 1)["total_hugepages"] == 12


# ----------------------------------------------------------------------- HTTP
def test_transfer_endpoint_happy_path(client):
    response = client.post("/api/transfers", json={
        "source_partition": 0, "target_partition": 1, "hugepages": 2,
        "remove_seconds": 1, "remove_will_succeed": True,
        "add_seconds": 1, "add_will_succeed": True,
    })
    assert response.status_code == 201
    payload = response.get_json()
    assert payload["transfer"]["transfer_id"] == "transfer-001"
    assert payload["state"]["active_transfer"]["transfer_id"] == "transfer-001"


def test_transfer_endpoint_rejects_overdraft_with_400(client):
    response = client.post("/api/transfers", json={
        "source_partition": 0, "target_partition": 1, "hugepages": 99,
        "remove_seconds": 1, "remove_will_succeed": True,
        "add_seconds": 1, "add_will_succeed": True,
    })
    assert response.status_code == 400
    assert "无法调出" in response.get_json()["error"]


def test_form_encoded_transfer_works(client):
    response = client.post("/api/transfers", data={
        "source_partition": "1", "target_partition": "0", "hugepages": "2",
        "remove_seconds": "1", "remove_will_succeed": "true",
        "add_seconds": "1", "add_will_succeed": "true",
    })
    assert response.status_code == 201
    assert response.get_json()["transfer"]["source_partition"] == 1


def test_http_transfer_with_real_clock_failure_and_return():
    from preempt.app import create_app, seed_engine
    from preempt.engine import DrillEngine

    http_client = create_app(seed_engine(DrillEngine(time.monotonic))).test_client()
    state = http_client.get("/api/state").get_json()
    p0_before = part(state, 0)["total_hugepages"]
    p1_before = part(state, 1)["total_hugepages"]
    response = http_client.post("/api/transfers", json={
        "source_partition": 0, "target_partition": 1, "hugepages": 2,
        "remove_seconds": 0.05, "remove_will_succeed": True,
        "add_seconds": 0.05, "add_will_succeed": False,
    })
    assert response.status_code == 201
    transfer_id = response.get_json()["transfer"]["transfer_id"]

    deadline = time.monotonic() + 3
    record = None
    while time.monotonic() < deadline:
        state = http_client.get("/api/state").get_json()
        record = transfer_by_id(state, transfer_id)
        if record["finished_at"] is not None:
            break
        time.sleep(0.02)
    assert record["state"] == "failed"
    assert record["add_step"]["result"] == "failed"
    state = http_client.get("/api/state").get_json()
    assert part(state, 0)["total_hugepages"] == p0_before
    assert part(state, 1)["total_hugepages"] == p1_before
    assert state["active_transfer"] is None
