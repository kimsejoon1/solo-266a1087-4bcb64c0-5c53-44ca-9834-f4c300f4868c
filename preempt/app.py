"""Web UI and JSON API for the Kubernetes preemption drill."""

from __future__ import annotations

import os
import time

from flask import Flask, jsonify, render_template, request

from .engine import DrillEngine
from .model import Priority, ValidationError


def seed_engine(engine: DrillEngine) -> DrillEngine:
    """A small mock node: two NUMA partitions, several low-priority pods.

    Partition 0: 32 cores / 16 huge pages, 22 cores / 6 pages already in use,
    so an emergency pod needing more than 10 cores has to preempt pods.
    Partition 1: 24 cores / 12 huge pages, 14 cores / 5 pages in use.
    """
    engine.add_partition(0, cores=32, hugepages=16)
    engine.add_partition(1, cores=24, hugepages=12)

    engine.add_pod(name="video-transcode-a", numa_partition=0, priority=Priority.LOW,
                   cores=8, hugepages=2, stop_seconds=4, will_succeed=True)
    engine.add_pod(name="video-transcode-b", numa_partition=0, priority=Priority.LOW,
                   cores=6, hugepages=1, stop_seconds=3, will_succeed=True)
    engine.add_pod(name="audio-transcode-c", numa_partition=0, priority=Priority.LOW,
                   cores=4, hugepages=2, stop_seconds=2, will_succeed=True)
    engine.add_pod(name="realtime-encoder", numa_partition=0, priority=Priority.EMERGENCY,
                   cores=4, hugepages=1, stop_seconds=1, will_succeed=True)

    engine.add_pod(name="batch-render-e", numa_partition=1, priority=Priority.LOW,
                   cores=8, hugepages=3, stop_seconds=5, will_succeed=True)
    engine.add_pod(name="batch-render-f", numa_partition=1, priority=Priority.LOW,
                   cores=4, hugepages=1, stop_seconds=2, will_succeed=True)
    engine.add_pod(name="realtime-encoder-g", numa_partition=1, priority=Priority.EMERGENCY,
                   cores=2, hugepages=1, stop_seconds=1, will_succeed=True)
    return engine


def _bool(value, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValidationError("成败标记必须是布尔值")


def _payload() -> dict:
    if request.is_json:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        return data
    return request.form.to_dict(flat=True)


def create_app(engine: DrillEngine | None = None) -> Flask:
    app = Flask(__name__)
    if engine is None:
        engine = DrillEngine(time.monotonic, default_stop_seconds=5.0)
        seed_engine(engine)
    app.config["ENGINE"] = engine

    @app.get("/")
    def index():
        state = engine.snapshot()
        return render_template("index.html", state=state)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/api/state")
    def api_state():
        return jsonify(engine.snapshot())

    def _drill_fields(data: dict) -> tuple:
        uids = data.get("pod_uids", [])
        if isinstance(uids, str):
            uids = [u for u in uids.split(",") if u.strip()]
        return (
            data.get("partition_index"),
            data.get("need_cores"),
            data.get("need_hugepages"),
            data.get("max_redrain_seconds"),
            uids,
        )

    @app.post("/api/drills/plan")
    def api_plan():
        data = _payload()
        result = engine.plan(*_drill_fields(data))
        return jsonify(result)

    @app.post("/api/drills")
    def api_start_drill():
        data = _payload()
        drill = engine.start_drill(*_drill_fields(data))
        return jsonify({
            "drill": drill.to_public_dict(engine.now()),
            "state": engine.snapshot(),
        }), 201

    @app.post("/api/transfers")
    def api_start_transfer():
        data = _payload()
        transfer = engine.start_transfer(
            source_partition=data.get("source_partition"),
            target_partition=data.get("target_partition"),
            hugepages=data.get("hugepages"),
            remove_seconds=data.get("remove_seconds"),
            remove_will_succeed=_bool(data.get("remove_will_succeed"), True),
            add_seconds=data.get("add_seconds"),
            add_will_succeed=_bool(data.get("add_will_succeed"), True),
        )
        return jsonify({
            "transfer": transfer.to_public_dict(engine.now()),
            "state": engine.snapshot(),
        }), 201

    @app.post("/api/pods/<uid>/settings")
    def api_pod_settings(uid: str):
        data = _payload()
        pod = engine.configure_pod(
            uid,
            stop_seconds=data.get("stop_seconds"),
            will_succeed=_bool(data.get("will_succeed")),
        )
        return jsonify({"pod": pod.to_dict()})

    @app.post("/api/reset")
    def api_reset():
        engine.reset()
        return jsonify(engine.snapshot())

    @app.errorhandler(ValidationError)
    def handle_validation(error: ValidationError):
        if request.path.startswith("/api/"):
            return jsonify({"error": str(error)}), 400
        return render_template("index.html", state=engine.snapshot(),
                               error=str(error)), 400

    return app


def main() -> None:
    app = create_app()
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug, use_reloader=False)


if __name__ == "__main__":
    main()
