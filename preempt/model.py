"""Domain model for the NUMA preemption drill.

A simulated Kubernetes node is split into NUMA partitions.  Each partition
owns its own pool of CPU cores and huge pages.  Draining a pod means sending a
stop signal, waiting for its simulated receipt, and (on success) returning the
pod's resources to its partition.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class Priority(str, enum.Enum):
    LOW = "low"
    EMERGENCY = "emergency"


class PodState(str, enum.Enum):
    RUNNING = "running"
    DRAINING = "draining"      # stop signal issued, receipt pending
    SUCCEEDED = "succeeded"    # receipt: stopped, resources released
    FAILED = "failed"          # receipt: stop failed, resources still held


class DrillStatus(str, enum.Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    CANCELLED = "cancelled"


class EmergencyState(str, enum.Enum):
    PENDING = "pending"        # waiting for receipts, launch not decided yet
    CANCELLED = "cancelled"    # launch cancelled; receipts keep converging
    RUNNING = "running"        # all stops succeeded and pod was launched


class TransferState(str, enum.Enum):
    REMOVING = "removing"      # source remove receipt pending, capacity untouched
    ADDING = "adding"          # source remove confirmed; target add receipt pending
    SUCCEEDED = "succeeded"    # target add confirmed; pages now in target headroom
    FAILED = "failed"          # a step failed; both partitions were restored


class ValidationError(ValueError):
    """A drill/settings submission that the engine refuses."""


def _as_int(value, label: str, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{label}必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{label}必须是整数") from None
    if number < minimum:
        raise ValidationError(f"{label}不得小于 {minimum}")
    return number


def _as_float(value, label: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{label}必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{label}必须是数字") from None
    if number != number or number < minimum or number > maximum:
        raise ValidationError(f"{label}必须在 {minimum:g} 到 {maximum:g} 之间")
    return number


@dataclass
class Pod:
    uid: str
    name: str
    numa_partition: int
    priority: Priority
    cores: int
    hugepages: int
    # Simulated drain behaviour, configurable from the web UI.  A drill
    # snapshots these when it starts, so later edits never affect it.
    stop_seconds: float = 5.0
    will_succeed: bool = True
    state: PodState = PodState.RUNNING
    stop_elapsed: float | None = None
    receipt_note: str = ""
    launched_by_drill: str | None = None
    # seed values restored by engine.reset()
    seed_stop_seconds: float = 5.0
    seed_will_succeed: bool = True

    @property
    def is_low_priority(self) -> bool:
        return self.priority == Priority.LOW

    def to_dict(self) -> dict:
        return {
            "uid": self.uid,
            "name": self.name,
            "numa_partition": self.numa_partition,
            "priority": self.priority.value,
            "cores": self.cores,
            "hugepages": self.hugepages,
            "stop_seconds": self.stop_seconds,
            "will_succeed": self.will_succeed,
            "state": self.state.value,
            "stop_elapsed": self.stop_elapsed,
            "receipt_note": self.receipt_note,
            "launched_by_drill": self.launched_by_drill,
        }


@dataclass
class Partition:
    index: int
    total_cores: int
    total_hugepages: int
    cores_in_use: int = 0
    hugepages_in_use: int = 0
    # Seed capacities restored by engine.reset() after a huge-page transfer.
    seed_total_cores: int | None = None
    seed_total_hugepages: int | None = None

    def __post_init__(self) -> None:
        if self.seed_total_cores is None:
            self.seed_total_cores = self.total_cores
        if self.seed_total_hugepages is None:
            self.seed_total_hugepages = self.total_hugepages

    @property
    def free_cores(self) -> int:
        return self.total_cores - self.cores_in_use

    @property
    def free_hugepages(self) -> int:
        return self.total_hugepages - self.hugepages_in_use

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "total_cores": self.total_cores,
            "total_hugepages": self.total_hugepages,
            "cores_in_use": self.cores_in_use,
            "hugepages_in_use": self.hugepages_in_use,
            "free_cores": self.free_cores,
            "free_hugepages": self.free_hugepages,
        }


@dataclass
class DrainRequest:
    """One planned stop.  `accept_at`/`finish_at` are times on the engine clock."""

    pod_uid: str
    accept_at: float
    finish_at: float
    will_succeed: bool
    expected_cores: int
    expected_hugepages: int
    issued: bool = False
    delivered: bool = False
    delivered_at: float | None = None
    cancelled: bool = False
    cancel_reason: str = ""

    @property
    def duration(self) -> float:
        return self.finish_at - self.accept_at

    def to_public_dict(self) -> dict:
        if self.delivered:
            result = "success" if self.will_succeed else "failed"
        elif self.cancelled:
            result = "cancelled"
        elif self.issued:
            result = "in_flight"
        else:
            result = "queued"
        return {
            "pod_uid": self.pod_uid,
            "accept_at": self.accept_at,
            "finish_at": self.finish_at,
            "duration": self.duration,
            "expected_cores": self.expected_cores,
            "expected_hugepages": self.expected_hugepages,
            "issued": self.issued,
            "delivered": self.delivered,
            "delivered_at": self.delivered_at,
            "result": result,
            "cancel_reason": self.cancel_reason,
        }


@dataclass
class Drill:
    drill_id: str
    partition_index: int
    need_cores: int
    need_hugepages: int
    max_redrain_seconds: float
    started_at: float
    requests: dict[str, DrainRequest]
    finished_at: float | None = None
    emergency_state: EmergencyState = EmergencyState.PENDING
    emergency_pod_uid: str | None = None
    note: str = ""

    @property
    def planned_seconds(self) -> float:
        return sum(r.duration for r in self.requests.values())

    @property
    def status(self) -> DrillStatus:
        if self.finished_at is not None:
            return (DrillStatus.SUCCEEDED
                    if self.emergency_state == EmergencyState.RUNNING
                    else DrillStatus.CANCELLED)
        if self.emergency_state == EmergencyState.CANCELLED:
            return DrillStatus.CANCELLED     # still draining, but launch cancelled
        return DrillStatus.RUNNING

    def elapsed(self, now: float) -> float:
        end = self.finished_at if self.finished_at is not None else now
        return max(0.0, end - self.started_at)

    def delivered_count(self) -> int:
        return sum(1 for r in self.requests.values() if r.delivered)

    def failed_count(self) -> int:
        return sum(1 for r in self.requests.values()
                   if r.delivered and not r.will_succeed)

    def cancelled_count(self) -> int:
        return sum(1 for r in self.requests.values() if r.cancelled)

    def in_flight_count(self) -> int:
        return sum(1 for r in self.requests.values()
                   if r.issued and not r.delivered and not r.cancelled)

    def queued_count(self) -> int:
        return sum(1 for r in self.requests.values()
                   if not r.issued and not r.delivered and not r.cancelled)

    def issued_count(self) -> int:
        return sum(1 for r in self.requests.values() if r.issued and not r.cancelled)

    def to_public_dict(self, now: float) -> dict:
        return {
            "drill_id": self.drill_id,
            "partition_index": self.partition_index,
            "need_cores": self.need_cores,
            "need_hugepages": self.need_hugepages,
            "max_redrain_seconds": self.max_redrain_seconds,
            "planned_seconds": self.planned_seconds,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": self.elapsed(now),
            "status": self.status.value,
            "emergency_state": self.emergency_state.value,
            "emergency_pod_uid": self.emergency_pod_uid,
            "delivered_count": self.delivered_count(),
            "failed_count": self.failed_count(),
            "cancelled_count": self.cancelled_count(),
            "in_flight_count": self.in_flight_count(),
            "queued_count": self.queued_count(),
            "issued_count": self.issued_count(),
            "request_count": len(self.requests),
            "note": self.note,
            "requests": [r.to_public_dict() for r in self.requests.values()],
        }


@dataclass
class TransferStep:
    """One simulated kernel operation of a huge-page transfer.

    ``kind`` is ``"remove"`` (source frees pages) or ``"add"`` (target gains
    pages).  Times are on the engine clock; the add step is scheduled up front
    but skipped when the remove receipt fails.
    """

    kind: str
    accept_at: float
    finish_at: float
    will_succeed: bool
    issued: bool = False
    delivered: bool = False
    delivered_at: float | None = None
    skipped: bool = False
    receipt_note: str = ""

    @property
    def duration(self) -> float:
        return self.finish_at - self.accept_at

    def to_public_dict(self) -> dict:
        if self.skipped:
            result = "skipped"
        elif self.delivered:
            result = "success" if self.will_succeed else "failed"
        elif self.issued:
            result = "in_flight"
        else:
            result = "queued"
        return {
            "kind": self.kind,
            "accept_at": self.accept_at,
            "finish_at": self.finish_at,
            "duration": self.duration,
            "will_succeed": self.will_succeed,
            "issued": self.issued,
            "delivered": self.delivered,
            "delivered_at": self.delivered_at,
            "skipped": self.skipped,
            "result": result,
            "receipt_note": self.receipt_note,
        }


@dataclass
class PageTransfer:
    """A batch of 2 MiB huge pages moved from one NUMA partition to another.

    Capacity only leaves the source when the remove receipt confirms it; the
    pages only count towards target headroom when the add receipt confirms.
    Any failure restores both partitions' original capacities.
    """

    transfer_id: str
    source_partition: int
    target_partition: int
    hugepages: int
    remove_step: TransferStep
    add_step: TransferStep
    started_at: float
    finished_at: float | None = None
    state: TransferState = TransferState.REMOVING
    note: str = ""

    @property
    def finished(self) -> bool:
        return self.finished_at is not None

    @property
    def remove_done(self) -> bool:
        return self.remove_step.delivered or self.remove_step.skipped

    def elapsed(self, now: float) -> float:
        end = self.finished_at if self.finished_at is not None else now
        return max(0.0, end - self.started_at)

    def to_public_dict(self, now: float) -> dict:
        return {
            "transfer_id": self.transfer_id,
            "source_partition": self.source_partition,
            "target_partition": self.target_partition,
            "hugepages": self.hugepages,
            "state": self.state.value,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": self.elapsed(now),
            "note": self.note,
            "remove_step": self.remove_step.to_public_dict(),
            "add_step": self.add_step.to_public_dict(),
        }
