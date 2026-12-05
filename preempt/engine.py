"""Preemption drill engine.

Hard rules enforced when a drill is submitted (validation is atomic and runs
again at start time):

* every selected pod must be low priority, currently running, and located on
  the drill's NUMA partition;
* the sum of the pods' simulated re-drain durations must not exceed the
  operator's upper bound;
* after all selected pods have stopped, the partition must have at least the
  requested CPU cores and huge pages free.

All stop signals are issued together when the drill starts, mirroring parallel
eviction.  Each receipt arrives after that pod's own simulated stop time; the
validated sum of those times is the operator's re-drain budget.  When a receipt
reports failure:

* the emergency pod launch is cancelled at once;
* every issued stop signal is kept and its receipt still updates pod state and
  partition headroom -- failed pods keep their resources, successful ones
  release theirs.

Time is supplied by a clock callable, so tests can jump virtual time.  The
Flask app wires it to ``time.monotonic``.
"""

from __future__ import annotations

import itertools
import threading
from typing import Callable

from .model import (
    DrainRequest,
    Drill,
    EmergencyState,
    Partition,
    Pod,
    PodState,
    Priority,
    ValidationError,
    _as_float,
    _as_int,
)


class DrillEngine:
    def __init__(self, clock: Callable[[], float] | None = None, *,
                 default_stop_seconds: float = 5.0) -> None:
        self._clock = clock or (lambda: 0.0)
        self._lock = threading.RLock()
        self.partitions: dict[int, Partition] = {}
        self.pods: dict[str, Pod] = {}
        self.drills: dict[str, Drill] = {}
        self._drill_counter = itertools.count(1)
        self._pod_counter = itertools.count(1)
        self.default_stop_seconds = default_stop_seconds

    # ---------------------------------------------------------------- setup
    def add_partition(self, index: int, cores: int, hugepages: int) -> Partition:
        with self._lock:
            index = _as_int(index, "NUMA 分区", minimum=0)
            cores = _as_int(cores, "核数", minimum=1)
            hugepages = _as_int(hugepages, "大页数", minimum=0)
            if index in self.partitions:
                raise ValidationError(f"NUMA 分区 {index} 已存在")
            part = Partition(index=index, total_cores=cores, total_hugepages=hugepages)
            self.partitions[index] = part
            return part

    def add_pod(self, *, name: str, numa_partition: int, priority: Priority,
                cores: int, hugepages: int, stop_seconds: float = 5.0,
                will_succeed: bool = True) -> Pod:
        with self._lock:
            if priority not in (Priority.LOW, Priority.EMERGENCY):
                raise ValidationError("Pod 优先级必须是 low 或 emergency")
            if not isinstance(name, str) or not name.strip():
                raise ValidationError("Pod 名称不能为空")
            part = self.partitions.get(_as_int(numa_partition, "NUMA 分区", 0))
            if part is None:
                raise ValidationError(f"NUMA 分区 {numa_partition} 不存在")
            cores = _as_int(cores, "Pod 核数", minimum=0)
            hugepages = _as_int(hugepages, "Pod 大页数", minimum=0)
            stop_seconds = _as_float(stop_seconds, "模拟停机耗时", 0.0, 3600.0)
            if part.cores_in_use + cores > part.total_cores:
                raise ValidationError(
                    f"分区 {part.index} 核数不足：已用 {part.cores_in_use}/{part.total_cores}"
                )
            if part.hugepages_in_use + hugepages > part.total_hugepages:
                raise ValidationError(
                    f"分区 {part.index} 大页不足：已用 {part.hugepages_in_use}/"
                    f"{part.total_hugepages}"
                )
            pod = Pod(
                uid=f"pod-{next(self._pod_counter):03d}",
                name=name.strip(),
                numa_partition=part.index,
                priority=priority,
                cores=cores,
                hugepages=hugepages,
                stop_seconds=stop_seconds,
                will_succeed=bool(will_succeed),
                seed_stop_seconds=stop_seconds,
                seed_will_succeed=bool(will_succeed),
            )
            part.cores_in_use += cores
            part.hugepages_in_use += hugepages
            self.pods[pod.uid] = pod
            return pod

    def configure_pod(self, uid: str, *, stop_seconds=None, will_succeed=None,
                      name=None, cores=None, hugepages=None) -> Pod:
        """Edit simulation knobs before a drill starts.

        Resource values are editable too; the partition usage is adjusted.
        Pods that are draining/succeeded/failed cannot be edited.
        """
        with self._lock:
            self._advance(self.now())
            pod = self._require_pod(uid)
            if pod.state != PodState.RUNNING:
                raise ValidationError(
                    f"Pod {pod.name} 当前状态为 {pod.state.value}，不能修改"
                )
            if any(d.finished_at is None and uid in d.requests for d in self.drills.values()):
                raise ValidationError(f"Pod {pod.name} 属于进行中的演练，不能修改")
            part = self.partitions[pod.numa_partition]
            if stop_seconds is not None:
                pod.stop_seconds = _as_float(stop_seconds, "模拟停机耗时", 0.0, 3600.0)
            if will_succeed is not None:
                pod.will_succeed = bool(will_succeed)
            if name is not None:
                if not str(name).strip():
                    raise ValidationError("Pod 名称不能为空")
                pod.name = str(name).strip()
            if cores is not None or hugepages is not None:
                new_cores = _as_int(pod.cores if cores is None else cores, "Pod 核数", 0)
                new_pages = _as_int(pod.hugepages if hugepages is None else hugepages,
                                   "Pod 大页数", 0)
                if (part.cores_in_use - pod.cores + new_cores) > part.total_cores:
                    raise ValidationError("修改后分区核数不足")
                if (part.hugepages_in_use - pod.hugepages + new_pages) > part.total_hugepages:
                    raise ValidationError("修改后分区大页不足")
                part.cores_in_use += new_cores - pod.cores
                part.hugepages_in_use += new_pages - pod.hugepages
                pod.cores, pod.hugepages = new_cores, new_pages
            return pod

    def reset(self) -> None:
        """Clear drills and restore every low-priority pod's resources."""
        with self._lock:
            for drill in self.drills.values():
                if drill.finished_at is None:
                    for request in drill.requests.values():
                        pod = self.pods.get(request.pod_uid)
                        if pod is not None and pod.state == PodState.DRAINING:
                            pod.state = PodState.RUNNING
            self.drills.clear()
            self._drill_counter = itertools.count(1)
            for pod in list(self.pods.values()):
                if pod.launched_by_drill is not None:
                    part = self.partitions[pod.numa_partition]
                    part.cores_in_use -= pod.cores
                    part.hugepages_in_use -= pod.hugepages
                    del self.pods[pod.uid]
            for pod in self.pods.values():
                pod.state = PodState.RUNNING
                pod.stop_elapsed = None
                pod.receipt_note = ""
                pod.stop_seconds = pod.seed_stop_seconds
                pod.will_succeed = pod.seed_will_succeed
            for part in self.partitions.values():
                part.cores_in_use = 0
                part.hugepages_in_use = 0
                for pod in self.pods.values():
                    if pod.numa_partition == part.index:
                        part.cores_in_use += pod.cores
                        part.hugepages_in_use += pod.hugepages

    # ------------------------------------------------------------ read views
    def now(self) -> float:
        return self._clock()

    def snapshot(self) -> dict:
        with self._lock:
            now = self.now()
            self._advance(now)
            return {
                "now": now,
                "partitions": [p.to_dict() for p in self._sorted_partitions()],
                "pods": [p.to_dict() for p in self._sorted_pods()],
                "drills": [d.to_public_dict(now) for d in self._sorted_drills()],
                "has_active_drill": any(d.finished_at is None for d in self.drills.values()),
            }

    def _sorted_partitions(self) -> list[Partition]:
        return sorted(self.partitions.values(), key=lambda p: p.index)

    def _sorted_pods(self) -> list[Pod]:
        return sorted(self.pods.values(),
                      key=lambda p: (p.numa_partition, p.priority.value, p.uid))

    def _sorted_drills(self) -> list[Drill]:
        return sorted(self.drills.values(),
                      key=lambda d: int(d.drill_id.rsplit("-", 1)[1]))

    def _require_pod(self, uid: str) -> Pod:
        pod = self.pods.get(str(uid))
        if pod is None:
            raise ValidationError(f"Pod {uid} 不存在")
        return pod

    # ------------------------------------------------------------ validation
    def plan(self, partition_index, need_cores, need_hugepages,
             max_redrain_seconds, pod_uids) -> dict:
        """Preview a drill: full validation, no stop signal issued."""
        with self._lock:
            now = self.now()
            self._advance(now)
            return self._validate(partition_index, need_cores, need_hugepages,
                                  max_redrain_seconds, pod_uids)

    def _validate(self, partition_index, need_cores, need_hugepages,
                  max_redrain_seconds, pod_uids) -> dict:
        part_index = _as_int(partition_index, "NUMA 分区", minimum=0)
        need_cores = _as_int(need_cores, "紧急 Pod 所需 CPU 核数", minimum=1)
        need_hugepages = _as_int(need_hugepages, "紧急 Pod 所需大页数", minimum=0)
        max_redrain = _as_float(max_redrain_seconds, "重转时长上限", 1.0, 86400.0)

        part = self.partitions.get(part_index)
        if part is None:
            raise ValidationError(f"NUMA 分区 {part_index} 不存在")

        if not isinstance(pod_uids, (list, tuple)) or not pod_uids:
            raise ValidationError("请至少勾选一个拟停 Pod")
        pod_uids = [str(uid) for uid in pod_uids]
        if len(set(pod_uids)) != len(pod_uids):
            raise ValidationError("拟停 Pod 列表中存在重复项")

        pods = [self._require_pod(uid) for uid in pod_uids]
        for pod in pods:
            if pod.state != PodState.RUNNING:
                raise ValidationError(
                    f"Pod {pod.name} 状态为 {pod.state.value}，今天不能再次停机"
                )
            if not pod.is_low_priority:
                raise ValidationError(f"Pod {pod.name} 不是低优先级 Pod，禁止抢占")
            if pod.numa_partition != part_index:
                raise ValidationError(
                    f"Pod {pod.name} 位于 NUMA 分区 {pod.numa_partition}，"
                    f"不能用于分区 {part_index} 的演练"
                )

        total_seconds = sum(p.stop_seconds for p in pods)
        if total_seconds > max_redrain + 1e-9:
            raise ValidationError(
                f"预计重转时长之和 {total_seconds:g}s 超过上限 {max_redrain:g}s"
            )

        released_cores = sum(p.cores for p in pods)
        released_pages = sum(p.hugepages for p in pods)
        remaining_cores = part.free_cores + released_cores
        remaining_pages = part.free_hugepages + released_pages
        if remaining_cores < need_cores:
            raise ValidationError(
                f"停机后分区剩余 {remaining_cores} 核，不足紧急 Pod所需的 {need_cores} 核"
            )
        if remaining_pages < need_hugepages:
            raise ValidationError(
                f"停机后分区剩余 {remaining_pages} 大页，不足紧急 Pod 所需的 {need_hugepages} 大页"
            )

        return {
            "ok": True,
            "partition_index": part.index,
            "pod_uids": pod_uids,
            "total_seconds": total_seconds,
            "max_redrain_seconds": max_redrain,
            "remaining_cores_after": remaining_cores,
            "remaining_hugepages_after": remaining_pages,
            "need_cores": need_cores,
            "need_hugepages": need_hugepages,
            "partition_free_cores": part.free_cores,
            "partition_free_hugepages": part.free_hugepages,
        }

    # ---------------------------------------------------------------- start
    def start_drill(self, partition_index, need_cores, need_hugepages,
                    max_redrain_seconds, pod_uids) -> Drill:
        with self._lock:
            now = self.now()
            self._advance(now)
            active = [d for d in self.drills.values() if d.finished_at is None]
            if active:
                raise ValidationError(
                    f"演练 {active[0].drill_id} 尚未结束，请等回执全部到齐后再发起"
                )
            check = self._validate(partition_index, need_cores, need_hugepages,
                                   max_redrain_seconds, pod_uids)

            drill_id = f"drill-{next(self._drill_counter):03d}"
            # All signals go out now; each receipt is due after its own
            # simulated stop time.  Their sum is checked against the budget.
            requests: dict[str, DrainRequest] = {}
            for uid in check["pod_uids"]:
                pod = self.pods[uid]
                requests[uid] = DrainRequest(
                    pod_uid=uid,
                    accept_at=now,
                    finish_at=now + pod.stop_seconds,
                    will_succeed=pod.will_succeed,
                    expected_cores=pod.cores,
                    expected_hugepages=pod.hugepages,
                )

            drill = Drill(
                drill_id=drill_id,
                partition_index=check["partition_index"],
                need_cores=check["need_cores"],
                need_hugepages=check["need_hugepages"],
                max_redrain_seconds=check["max_redrain_seconds"],
                started_at=now,
                requests=requests,
            )
            self.drills[drill_id] = drill
            self._advance(now)                     # issue all stop signals now
            self.prune()
            return drill

    # ------------------------------------------------------- event machinery
    def _advance(self, now: float) -> None:
        """Process issue/finish events up to `now`, in chronological order."""
        while True:
            event = self._next_event(now)
            if event is None:
                break
            when, kind, drill, request = event
            if kind == "issue":
                self._issue(drill, request)
            else:
                self._receive(drill, request, when)

        for drill in self.drills.values():
            if drill.finished_at is None and not self._has_pending(drill):
                self._finalize(drill)

    def _next_event(self, now: float):
        best = None
        for drill in self.drills.values():
            if drill.finished_at is not None:
                continue
            for request in drill.requests.values():
                if request.cancelled or request.delivered:
                    continue
                when = request.finish_at if request.issued else request.accept_at
                if when > now + 1e-9:
                    continue
                kind = "finish" if request.issued else "issue"
                key = (when, 0 if kind == "issue" else 1, drill.drill_id, request.pod_uid)
                if best is None or key < best[0]:
                    best = (key, drill, request, when, kind)
        if best is None:
            return None
        _, drill, request, when, kind = best
        return when, kind, drill, request

    @staticmethod
    def _has_pending(drill: Drill) -> bool:
        return any(not r.delivered and not r.cancelled for r in drill.requests.values())

    def _issue(self, drill: Drill, request: DrainRequest) -> None:
        request.issued = True
        pod = self.pods.get(request.pod_uid)
        if pod is not None and pod.state == PodState.RUNNING:
            pod.state = PodState.DRAINING

    def _receive(self, drill: Drill, request: DrainRequest, when: float) -> None:
        pod = self.pods.get(request.pod_uid)
        request.delivered = True
        request.delivered_at = when
        if pod is None:
            request.cancelled = True
            request.delivered = False
            self._cancel(drill, "拟停 Pod 已从模拟节点消失，回执视为失败")
            return
        pod.stop_elapsed = request.finish_at - request.accept_at
        part = self.partitions[pod.numa_partition]
        if request.will_succeed:
            pod.state = PodState.SUCCEEDED
            pod.receipt_note = "停机回执：成功，资源已释放"
            part.cores_in_use -= pod.cores
            part.hugepages_in_use -= pod.hugepages
        else:
            pod.state = PodState.FAILED
            pod.receipt_note = "停机回执：失败，资源未释放"
            self._cancel(drill, f"Pod {pod.name} 停机回执失败")

    def _cancel(self, drill: Drill, reason: str) -> None:
        if drill.emergency_state != EmergencyState.PENDING:
            return
        drill.emergency_state = EmergencyState.CANCELLED
        drill.note = (f"{reason}；紧急 Pod 启动已取消。"
                      "已发出的停机继续按回执更新 Pod 状态与分区余量")

    def _finalize(self, drill: Drill) -> None:
        delivered = [r for r in drill.requests.values() if r.delivered]
        drill.finished_at = max(
            (r.delivered_at or drill.started_at for r in delivered),
            default=drill.started_at,
        )
        if drill.emergency_state == EmergencyState.CANCELLED:
            return
        self._launch_emergency(drill)

    def _launch_emergency(self, drill: Drill) -> None:
        part = self.partitions[drill.partition_index]
        if (part.free_cores < drill.need_cores
                or part.free_hugepages < drill.need_hugepages):
            # Defensive: plans are validated, but never over-commit the partition.
            drill.emergency_state = EmergencyState.CANCELLED
            drill.note = "全部停机成功，但分区余量不足，紧急 Pod 未启动"
            return
        pod = Pod(
            uid=f"pod-{next(self._pod_counter):03d}",
            name=f"emergency-{drill.drill_id}",
            numa_partition=drill.partition_index,
            priority=Priority.EMERGENCY,
            cores=drill.need_cores,
            hugepages=drill.need_hugepages,
            stop_seconds=0.0,
            will_succeed=True,
            launched_by_drill=drill.drill_id,
        )
        part.cores_in_use += pod.cores
        part.hugepages_in_use += pod.hugepages
        self.pods[pod.uid] = pod
        drill.emergency_pod_uid = pod.uid
        drill.emergency_state = EmergencyState.RUNNING
        drill.note = "全部停机成功，紧急 Pod 已启动"

    # --------------------------------------------------------------- cleanup
    def prune(self) -> None:
        """Keep an active drill plus the most recent finished ones."""
        with self._lock:
            finished = sorted(
                (d for d in self.drills.values() if d.finished_at is not None),
                key=lambda d: int(d.drill_id.rsplit("-", 1)[1]),
            )
            for drill in finished[:-20]:
                del self.drills[drill.drill_id]
