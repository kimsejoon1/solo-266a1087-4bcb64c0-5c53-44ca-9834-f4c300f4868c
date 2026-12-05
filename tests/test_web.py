import pytest

import time

from preempt.app import create_app, seed_engine
from preempt.engine import DrillEngine


@pytest.fixture
def api_client(app):
    return app.test_client()


def json_of(response):
    return response.get_json()


def uid_named(client, name):
    state = json_of(client.get("/api/state"))
    return next(p["uid"] for p in state["pods"] if p["name"] == name)


def test_index_page_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "抢占演练" in html
    assert "video-transcode-a" in html
    assert 'id="initial-state"' in html


def test_state_api_shape(client):
    state = json_of(client.get("/api/state"))
    assert [p["index"] for p in state["partitions"]] == [0, 1]
    assert {"now", "partitions", "pods", "drills", "has_active_drill"} <= set(state)
    assert any(p["priority"] == "emergency" for p in state["pods"])


def test_healthz(client):
    assert client.get("/healthz").get_json() == {"status": "ok"}


def test_plan_endpoint_reports_error_as_400(client):
    response = client.post("/api/drills/plan", json={
        "partition_index": 0, "need_cores": 99, "need_hugepages": 0,
        "max_redrain_seconds": 10, "pod_uids": ["pod-001"],
    })
    assert response.status_code == 400
    assert "不足" in response.get_json()["error"]


def test_start_and_observe_via_http_with_real_clock():
    engine = DrillEngine(time.monotonic)
    seed_engine(engine)
    client = create_app(engine).test_client()
    state = json_of(client.get("/api/state"))
    low = [p["uid"] for p in state["pods"]
           if p["priority"] == "low" and p["numa_partition"] == 0]
    # Make the drill fast so the real monotonic clock can finish it.
    for uid in low:
        response = client.post(f"/api/pods/{uid}/settings",
                               json={"stop_seconds": 0.05})
        assert response.status_code == 200
    response = client.post("/api/drills", json={
        "partition_index": 0, "need_cores": 12, "need_hugepages": 4,
        "max_redrain_seconds": 10, "pod_uids": low,
    })
    assert response.status_code == 201
    drill_id = response.get_json()["drill"]["drill_id"]
    state = json_of(client.get("/api/state"))
    assert state["has_active_drill"] is True
    # Poll like the browser does until receipts arrive.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        state = json_of(client.get("/api/state"))
        record = next(d for d in state["drills"] if d["drill_id"] == drill_id)
        if record["finished_at"] is not None:
            break
        time.sleep(0.02)
    record = next(d for d in state["drills"] if d["drill_id"] == drill_id)
    assert record["status"] == "succeeded"
    assert record["emergency_pod_uid"]
    assert state["has_active_drill"] is False
    assert any(p["launched_by_drill"] == drill_id for p in state["pods"])


def test_pod_settings_validation(client):
    good = uid_named(client, "video-transcode-a")
    response = client.post(f"/api/pods/{good}/settings",
                           json={"stop_seconds": -1})
    assert response.status_code == 400
    assert "耗时" in response.get_json()["error"]
    response = client.post("/api/pods/pod-999/settings", json={"stop_seconds": 1})
    assert response.status_code == 400


def test_pod_settings_cannot_change_while_draining(client):
    a = uid_named(client, "video-transcode-a")
    client.post(f"/api/pods/{a}/settings", json={"stop_seconds": 3})
    b = uid_named(client, "video-transcode-b")
    response = client.post("/api/drills", json={
        "partition_index": 0, "need_cores": 12, "need_hugepages": 4,
        "max_redrain_seconds": 10, "pod_uids": [a, b],
    })
    assert response.status_code == 201
    response = client.post(f"/api/pods/{a}/settings", json={"will_succeed": False})
    assert response.status_code == 400
    assert "不能修改" in response.get_json()["error"]


def test_reset_restores_seed_state(client):
    a = uid_named(client, "video-transcode-a")
    client.post(f"/api/pods/{a}/settings", json={"will_succeed": False})
    client.post("/api/drills", json={
        "partition_index": 0, "need_cores": 12, "need_hugepages": 4,
        "max_redrain_seconds": 10, "pod_uids": [a],
    })
    response = client.post("/api/reset")
    assert response.status_code == 200
    state = response.get_json()
    assert state["drills"] == []
    pod = next(p for p in state["pods"] if p["uid"] == a)
    assert pod["state"] == "running"
    assert pod["will_succeed"] is True
    assert state["partitions"][0]["free_cores"] == 10


def test_form_encoded_plan_also_works(client):
    response = client.post("/api/drills/plan", data={
        "partition_index": "0", "need_cores": "12", "need_hugepages": "4",
        "max_redrain_seconds": "10", "pod_uids": "pod-001,pod-002",
    })
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
